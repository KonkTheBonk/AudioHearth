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
from speaker_matching import GENERIC_ALIASES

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




def collect_unresolved(vault_path: Path, book_name: str, characters: list, labels=None) -> list:
    """Every distinct unresolved label, with the passages it occurs in.

    Occurrences are grouped into CONTIGUOUS PASSAGES rather than one window
    each. A label's occurrences cluster -- "THE STAFF MEMBER" had six inside
    fourteen lines -- so per-occurrence windows rendered the same passage up to
    3.7 times under different headers, and a reader cannot tell the repeats
    apart from separate evidence.

    Each occurrence keeps its line index, because the answer is per line: the
    same label can cover two speakers in one conversation, and there has to be
    a way to say so.

    Returns [{"speaker", "count", "units",
              "passages": [{"unit", "start", "lines": [{"index", "speaker",
                            "text", "marked"}]}]}], commonest label first.
    """
    index = speaker_matching.build_alias_index(characters)
    presence = speaker_matching.build_presence(characters)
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
        hits = {}
        for i, line in enumerate(lines):
            speaker = (line.get("speaker") or "").strip()
            if not speaker or speaker_matching.match_speaker(speaker, index, label, presence):
                continue
            # Same exclusions the other script readers apply. NARRATOR is
            # normally in the cast (ensure_narrator pins it), so this rarely
            # bites -- but a book whose cast lost it would otherwise have every
            # narration line queued as a question. A pronoun or bare title is
            # excluded for the reason collect_unmatched_speaker_samples gives:
            # a floating "I" stands in for whoever is speaking, and binding it
            # to one character misattributes every line it covers.
            if speaker.upper() == "NARRATOR" or speaker.lower() in GENERIC_ALIASES:
                continue
            hits.setdefault(speaker, []).append(i)
        for speaker, idx in hits.items():
            entry = found.setdefault(speaker, {"speaker": speaker, "count": 0,
                                               "units": set(), "passages": []})
            entry["count"] += len(idx)
            entry["units"].add(label)
            for start, end, marked in _merge_windows(idx, len(lines)):
                entry["passages"].append({
                    "unit": label, "start": start,
                    "lines": [{"index": j,
                               "speaker": (lines[j].get("speaker") or "?").strip(),
                               "text": (lines[j].get("text") or "").strip(),
                               "marked": j in marked}
                              for j in range(start, end + 1)],
                })
    for entry in found.values():
        entry["units"] = sorted(entry["units"])
    return sorted(found.values(), key=lambda e: -e["count"])


def _merge_windows(indices: list, n_lines: int) -> list:
    """Collapse +/-CONTEXT_LINES windows into contiguous (start, end, marked)
    spans. Two occurrences twenty lines apart share context; rendering both
    windows in full repeats it and invents a boundary that is not in the book.
    """
    spans = []
    for i in sorted(indices):
        lo, hi = max(0, i - CONTEXT_LINES), min(n_lines - 1, i + CONTEXT_LINES)
        if spans and lo <= spans[-1][1] + 1:
            spans[-1][1] = max(spans[-1][1], hi)
            spans[-1][2].add(i)
        else:
            spans.append([lo, hi, {i}])
    return [(a, b, m) for a, b, m in spans]


def _render(line: dict) -> str:
    """One script line, numbered so an answer can point at it.

    The number is what makes a per-line answer possible, and the marker is what
    separates "identify this" from "here is who was already known" -- without
    it, a line under question renders identically to a resolved one, which is
    how a label ended up appearing as both the question and its own context.
    """
    body = f'{line["speaker"]}: "{line["text"]}"'
    return (f'>>> {line["index"]:>5}  {body}' if line["marked"]
            else f'    {line["index"]:>5}  {body}')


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
    """The passages for ONE label, marked lines numbered so answers can name them."""
    parts = []
    for n, passage in enumerate(entry["passages"], 1):
        where = f'{passage["unit"]}' + (f", passage {n}" if len(entry["passages"]) > 1 else "")
        parts.append(f"--- {where} ---")
        parts.extend(_render(l) for l in passage["lines"])
        parts.append("")
    return "\n".join(parts)


def apply_resolutions(vault_path: Path, book_name: str, resolutions: dict,
                      progress_callback=None, labels=None) -> dict:
    """Rewrite resolved speakers in the scripts on disk.

    `resolutions` is {(unit label, line index): canonical name} -- keyed by
    LINE, not by script label. A label can cover two speakers in one
    conversation, so rewriting every line that carries a label would put one
    character's words in the other's voice; only the lines actually answered
    for are touched.

    A line absent from the mapping is left exactly as it was: an unresolved
    speaker narrates through the generic-voice path, which is a known and
    visible compromise, whereas a wrong one is silent.

    `labels` restricts the write to units that currently exist -- see
    collect_unresolved. Without it a script stranded by an earlier labelling
    scheme is rewritten too.
    """
    changed = {"lines": 0, "units": []}
    script_dir = vault_path / book_name / "script"
    by_unit = {}
    for (unit, idx), name in resolutions.items():
        if name:
            by_unit.setdefault(unit, {})[idx] = name
    for unit, wanted in sorted(by_unit.items()):
        if labels is not None and unit not in labels:
            continue
        path = script_dir / f"Chapter {unit}.json"
        try:
            lines = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        touched = 0
        for idx, name in wanted.items():
            if 0 <= idx < len(lines):
                lines[idx]["speaker"] = name
                touched += 1
        if touched:
            # The script only. Its `.hash` sidecar records the hash of the
            # SOURCE span, not of this file, so reassigning a speaker leaves
            # the unit correctly marked as chunked and does not trigger a
            # re-chunk. Narration's own content hash does cover the lines, so
            # any chapter already rendered shows as dirty for exactly the lines
            # whose voice changed -- right, since they must be re-rendered.
            fileio.atomic_write_text(path, json.dumps(lines, indent=2, ensure_ascii=False))
            changed["lines"] += touched
            changed["units"].append(unit)
            if progress_callback:
                progress_callback({"message": f"  Chapter {unit}: {touched} line(s) reassigned"})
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
        if not isinstance(item, dict) or not isinstance(item.get("line"), int):
            return None
        name = item.get("name")
        if name is not None and not str(name).strip():
            return None
    return payload


def resolve_label(entry: dict, characters: list, model: str = None,
                  reasoning_effort: str = "low", progress_callback=None) -> dict:
    """Ask about ONE label. Returns {(unit, line index): name} for confident hits.

    One label per call, not a batch. Batching was introduced to amortise the
    cast block and then measured at ~1,500 tokens of ~23,000 -- about 5% -- so
    it bought almost nothing, while splicing six unrelated scenes into one
    context. Worse, labels cluster: each question's context contained the OTHER
    labels being asked about in the same call, rendered identically to resolved
    speakers, so a label appeared as established fact and as the question at the
    same time. The cast block is a shared prefix, so the server's prefix cache
    absorbs most of the per-call cost anyway.

    Answers are per LINE. A label can cover two speakers -- "THE STAFF MEMBER"
    was Jax for three lines and Jonno for three, in one conversation -- and a
    single answer per label cannot express that, so it silently averaged.
    """
    marked = {(p["unit"], l["index"]) for p in entry["passages"] for l in p["lines"] if l["marked"]}
    prompt = (_USER_TEMPLATE
              .replace("{cast}", cast_block(characters))
              .replace("{label}", entry["speaker"])
              .replace("{count}", str(entry["count"]))
              .replace("{passages}", build_question(entry)))
    answers = llm.chat_with_retry(
        prompt, RESOLVE_MAX_TOKENS, RESOLVE_MAX_RETRIES, f"resolve:{entry['speaker']}", _validate,
        system=_SYSTEM_PROMPT, reasoning_effort=reasoning_effort, progress_callback=progress_callback,
        **({"model": model} if model else {}),
    )
    if not answers:
        return {}

    known = {c.get("name") for c in characters}
    where = {c.get("name"): set(c.get("chapters_present") or []) for c in characters}
    unit_of = {i: u for (u, i) in marked}
    out = {}
    for item in answers:
        line, name, why = item.get("line"), item.get("name"), (item.get("why") or "").strip()
        if not isinstance(line, int) or line not in unit_of:
            continue                      # an index nobody asked about
        unit = unit_of[line]
        if not name:
            if progress_callback:
                progress_callback({"message": f"  {entry['speaker']} -> (unresolved) on line #{line}  -- {why or 'no decision'}"})
            continue
        if name not in known:
            if progress_callback:
                progress_callback({"message": f"  {entry['speaker']} -> REJECTED {name!r} on line #{line}  -- not in the cast"})
            continue
        # See run_pass: a character placed in a chapter they never appear in is
        # wrong however well it argues, and the argument is the untrustworthy part.
        seen_in = where.get(name) or set()
        if seen_in and unit not in seen_in:
            if progress_callback:
                progress_callback({"message": f"  {entry['speaker']} -> REJECTED {name!r} on line #{line}  -- "
                                              f"they do not appear in {unit}"})
            continue
        out[(unit, line)] = (name, entry["speaker"])
        if progress_callback:
            progress_callback({"message": f"  {entry['speaker']} [{line}] -> {name}  ({why})"})
    return out


def run_pass(vault_path: Path, book_name: str, characters: list, model: str = None,
             reasoning_effort: str = "low", progress_callback=None, cancel_event=None,
             dry_run: bool = False, labels=None, workers: int = None) -> dict:
    """Resolve what the first chunking pass could not, then rewrite the scripts.

    One call per label, run in parallel across the preset's slots. This is by
    far the cheapest LLM stage in the project -- a real book's first five units
    produced 19 labels over 48 lines, against the ~1,300 calls chunking needs --
    so there is nothing here worth optimising and no reason to put two labels in
    one context to save a round-trip.

    `dry_run` returns the proposal without touching anything, which is what the
    review surface shows before a human accepts it.
    """
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    entries = collect_unresolved(vault_path, book_name, characters, labels=labels)
    if not entries:
        report("No unresolved speakers -- nothing to do.")
        return {"resolved": {}, "unresolved": [], "changed": {"lines": 0, "units": []}}

    total_lines = sum(e["count"] for e in entries)
    passages = sum(len(e["passages"]) for e in entries)
    n_workers = max(1, min(workers or 1, len(entries)))
    report(f"{len(entries)} unresolved label(s) covering {total_lines} line(s) in {passages} passage(s); "
           f"one call per label across {n_workers} worker(s), full cast and "
           f"+/-{CONTEXT_LINES} lines either side.", current=0, total=len(entries))

    resolved = {}
    lock = threading.Lock()
    done = 0

    def run_one(entry):
        if cancel_event is not None and cancel_event.is_set():
            return {}
        return resolve_label(entry, characters, model=model,
                             reasoning_effort=reasoning_effort,
                             progress_callback=progress_callback)

    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        futures = {pool.submit(run_one, e): e for e in entries}
        for future in as_completed(futures):
            entry = futures[future]
            try:
                answers = future.result()
            except Exception as e:
                report(f"{entry['speaker']}: failed -- {type(e).__name__}: {e}")
                answers = {}
            with lock:
                resolved.update(answers)
                done += 1
                seen = done
            report(f"{seen}/{len(entries)} label(s) considered", current=seen, total=len(entries))

    # A label counts as still unresolved only if NO occurrence of it was
    # answered -- a label split between two speakers is partly resolved, and
    # reporting it as untouched would hide exactly the case worth seeing.
    answered_labels = set()
    for e in entries:
        marked = {(p["unit"], l["index"]) for p in e["passages"] for l in p["lines"] if l["marked"]}
        if marked & set(resolved):
            answered_labels.add(e["speaker"])
    still = [e["speaker"] for e in entries if e["speaker"] not in answered_labels]
    recovered = len(resolved)
    report(f"Identified {recovered} line(s) across {len(answered_labels)} of {len(entries)} label(s). "
           f"{len(still)} label(s) left for the generic-voice path.")

    changed = ({"lines": 0, "units": []} if dry_run else
               apply_resolutions(vault_path, book_name,
                                 {k: n for k, (n, _lbl) in resolved.items()},
                                 progress_callback, labels=labels))
    return {"resolved": {f"{u}#{i}": n for (u, i), (n, _lbl) in resolved.items()},
            "resolved_keys": [[u, i, n, lbl] for (u, i), (n, lbl) in resolved.items()],
            "unresolved": still, "changed": changed}
