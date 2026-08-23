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

# A composed payload for ONE occurrence is the cast block (~1,500 tokens) plus a
# window of about 21 script lines. Real ones measure 2,500-7,500. Anything far
# above that means the window was built wrong, not that the scene is long --
# before the call unit became a single line, "JAX" composed a ~71,700-token
# payload from its 210 occurrences and could never have succeeded on a
# 60,000-token slot. Warned about rather than clamped, because the size is a
# symptom of a construction bug and clamping would hide it.
MAX_PROMPT_TOKENS = 15000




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
    presence = speaker_matching.build_presence(
        characters, vault_path / book_name / "script")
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


def cast_block(characters: list, here: str = None, presence: dict = None) -> str:
    """The whole cast, names and descriptors kept apart, with WHERE each appears.

    Descriptors are included precisely because a label like "the tiny form" is
    one -- the point of this pass is to intersect several of them with the
    scene, which is impossible if they are hidden or presented as names.

    The chapter list is spelled out rather than counted. "appears in 4
    chapter(s)" is not actionable: it says a character is minor, not whether
    they could be in THIS scene. The labels themselves let the model narrow
    candidates to those present nearby -- with the caveat, stated in the
    prompt, that presence narrows and never decides, since a character can be
    named for the first time chapters after they first speak.

    `here` marks the chapter being corrected, so "also in this chapter" is
    visible at a glance instead of requiring a cross-reference.

    `presence` should be the script-enriched map from
    speaker_matching.build_presence, NOT raw chapters_present. Phase A's list is
    incomplete -- 9 of 46 characters on a real book speak in a chapter it never
    recorded -- and showing the incomplete version argues against correct
    answers: Hephaestus is named outright in Book 1 21 while his
    chapters_present omits it, so the cast block was telling the model he could
    not be there.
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
        where = sorted((presence or {}).get(c.get("name")) or c.get("chapters_present") or [])
        if where:
            mark = "  <-- ALSO IN THIS CHAPTER" if here and here in where else ""
            row += f" (in: {', '.join(where)}){mark}"
        out.append(row)
    return "\n".join(out)


def occurrences(entry: dict) -> list:
    """One asking-unit per MARKED line: {"speaker", "unit", "index", "lines"}.

    The call is one line, not one label. A label's payload was previously every
    occurrence it has, which is unbounded -- "JAX" has 210 across the book, and
    its composed prompt reached ~71,700 tokens, overflowing a 60,000-token slot
    outright so the call could never succeed. Even where a larger slot holds it,
    a single call deciding 210 targets is the wrong question.

    Nothing is lost by splitting. The window around one occurrence still
    contains its neighbours as context -- for the six-line "THE STAFF MEMBER"
    conversation, the window around line 111 still shows 103 through 116 -- so
    the model sees the same alternation it needs, and makes one decision instead
    of six at once.
    """
    out = []
    for passage in entry["passages"]:
        lines = passage["lines"]
        by_index = {l["index"]: n for n, l in enumerate(lines)}
        for line in lines:
            if not line["marked"]:
                continue
            pos = by_index[line["index"]]
            lo = max(0, pos - CONTEXT_LINES)
            hi = min(len(lines), pos + CONTEXT_LINES + 1)
            window = [dict(l, marked=(l["index"] == line["index"])) for l in lines[lo:hi]]
            out.append({"speaker": entry["speaker"], "unit": passage["unit"],
                        "index": line["index"], "lines": window})
    return out


def build_question(occurrence: dict) -> str:
    """The passage around ONE marked line, numbered so the answer can name it."""
    return "\n".join([f'--- {occurrence["unit"]} ---',
                       *(_render(l) for l in occurrence["lines"])])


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


# Below this, a named answer is treated as undecided. The model is asked for a
# 0-100 confidence, and an answer it scores low is one it would rather not have
# given -- accepting those is how a guess becomes a permanent misattribution.
# 60 rather than 50: the cost is asymmetric, since a declined label is visible
# in the review panel while a wrong one is silent until someone hears it.
MIN_CONFIDENCE = 60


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
        conf = item.get("confidence")
        if conf is not None and not isinstance(conf, (int, float)):
            return None
        alts = item.get("alternatives")
        if alts is not None and not isinstance(alts, list):
            return None
    return payload


def resolve_occurrence(occurrence: dict, characters: list, model: str = None,
                       reasoning_effort: str = "low", progress_callback=None,
                       presence: dict = None) -> dict:
    """Ask about ONE line. Returns {(unit, index): (name, label)} or {}.

    One line per call, not a batch and not a whole label. Batching labels
    spliced unrelated scenes into one context and made each question's context
    contain the other questions; batching a label's occurrences made the payload
    unbounded and asked for hundreds of decisions at once. Both were introduced
    to save round-trips on the cheapest stage in the project.
    """
    label, unit, index = occurrence["speaker"], occurrence["unit"], occurrence["index"]
    prompt = (_USER_TEMPLATE
              .replace("{cast}", cast_block(characters, here=unit, presence=presence))
              .replace("{label}", label)
              .replace("{chapter}", unit)
              .replace("{count}", "1")
              .replace("{passages}", build_question(occurrence)))

    # A composed payload this large is a bug in how it was built, not a big
    # scene -- see occurrences(). Report it rather than letting the call fail
    # with an opaque context-exceeded error, or silently succeed on a preset
    # whose slot happens to be larger.
    est = len(prompt) / llm.CHARS_PER_TOKEN
    if est > MAX_PROMPT_TOKENS and progress_callback:
        progress_callback({"message": f"  WARNING: payload for {label} line #{index} is ~{est:.0f} "
                                      f"tokens, over the {MAX_PROMPT_TOKENS} expected for a single "
                                      f"occurrence -- the window is being built wrong."})

    answers = llm.chat_with_retry(
        prompt, RESOLVE_MAX_TOKENS, RESOLVE_MAX_RETRIES, f"resolve:{label}", _validate,
        system=_SYSTEM_PROMPT, reasoning_effort=reasoning_effort, progress_callback=progress_callback,
        **({"model": model} if model else {}),
    )
    if not answers:
        return {}

    known = {c.get("name") for c in characters}
    where = presence or {c.get("name"): set(c.get("chapters_present") or []) for c in characters}
    for item in answers:
        if item.get("line") != index:
            continue                      # an answer about a line we did not ask
        name, why = item.get("name"), (item.get("why") or "").strip()
        conf = item.get("confidence")
        alts = [a for a in (item.get("alternatives") or [])
                if isinstance(a, dict) and str(a.get("name") or "").strip()]
        if not name:
            note = ""
            if alts:
                note = "  candidates: " + ", ".join(
                    f"{a['name']} ({a.get('confidence', '?')}%)" for a in alts[:3])
            if progress_callback:
                progress_callback({"message": f"  {label} -> (unresolved) on line #{index}  -- "
                                              f"{why or 'no decision'}{note}"})
            return {}
        if name not in known:
            if progress_callback:
                progress_callback({"message": f"  {label} -> REJECTED {name!r} on line #{index}  -- not in the cast"})
            return {}
        seen_in = where.get(name) or set()
        if seen_in and unit not in seen_in:
            if progress_callback:
                progress_callback({"message": f"  {label} -> REJECTED {name!r} on line #{index}  -- "
                                              f"they do not appear in {unit}"})
            return {}
        # An answer the model itself scores low is one it would rather not have
        # given. Declining is visible; a low-confidence acceptance is not.
        if isinstance(conf, (int, float)) and conf < MIN_CONFIDENCE:
            if progress_callback:
                progress_callback({"message": f"  {label} -> declined {name!r} on line #{index}  -- "
                                              f"only {conf}% confident ({why})"})
            return {}
        if progress_callback:
            shown = f" [{conf}%]" if isinstance(conf, (int, float)) else ""
            progress_callback({"message": f"  {label} -> {name} on line #{index}{shown}  ({why})"})
        return {(unit, index): (name, label)}
    return {}


def run_pass(vault_path: Path, book_name: str, characters: list, model: str = None,
             reasoning_effort: str = "low", progress_callback=None, cancel_event=None,
             dry_run: bool = False, labels=None, workers: int = None) -> dict:
    """Resolve what the first chunking pass could not, then rewrite the scripts.

    One call per unresolved LINE, run in parallel across the preset's slots.
    This is by far the cheapest LLM stage in the project, so there is nothing
    here worth batching for -- and every attempt to batch has cost correctness:
    grouping labels put each question's context inside another question, and
    grouping a label's occurrences made the payload unbounded.

    `dry_run` returns the proposal without touching anything, which is what the
    review surface shows before a human accepts it.
    """
    def report(message, **extra):
        if progress_callback:
            progress_callback({"message": message, **extra})

    entries = collect_unresolved(vault_path, book_name, characters, labels=labels)
    # Built once, from Phase A plus the script -- see cast_block on why the raw
    # chapters_present is not good enough to show the model.
    presence = speaker_matching.build_presence(characters, vault_path / book_name / "script")
    todo = [o for e in entries for o in occurrences(e)]
    if not todo:
        report("No unresolved speakers -- nothing to do.")
        return {"resolved": {}, "resolved_keys": [], "unresolved": [],
                "changed": {"lines": 0, "units": []}}

    n_workers = max(1, min(workers or 1, len(todo)))
    report(f"{len(entries)} unresolved label(s) covering {len(todo)} line(s); "
           f"one call per line across {n_workers} worker(s), full cast and "
           f"+/-{CONTEXT_LINES} lines either side.", current=0, total=len(todo))

    resolved = {}
    lock = threading.Lock()
    done = 0

    def run_one(occurrence):
        if cancel_event is not None and cancel_event.is_set():
            return {}
        return resolve_occurrence(occurrence, characters, model=model,
                                  reasoning_effort=reasoning_effort,
                                  progress_callback=progress_callback,
                                  presence=presence)

    with ThreadPoolExecutor(max_workers=n_workers) as pool:
        futures = {pool.submit(run_one, o): o for o in todo}
        for future in as_completed(futures):
            o = futures[future]
            try:
                answer = future.result()
            except Exception as e:
                report(f"{o['speaker']} line #{o['index']}: failed -- {type(e).__name__}: {e}")
                answer = {}
            with lock:
                resolved.update(answer)
                done += 1
                seen = done
            report(f"{seen}/{len(todo)} line(s) considered", current=seen, total=len(todo))

    # A label counts as still unresolved only if NO occurrence of it was
    # answered -- a label split between two speakers is partly resolved, and
    # reporting it as untouched would hide exactly the case worth seeing.
    answered = {lbl for (_u, _i), (_n, lbl) in resolved.items()}
    still = [e["speaker"] for e in entries if e["speaker"] not in answered]
    report(f"Identified {len(resolved)} line(s) across {len(answered)} of {len(entries)} label(s). "
           f"{len(still)} label(s) left for the generic-voice path.")

    changed = ({"lines": 0, "units": []} if dry_run else
               apply_resolutions(vault_path, book_name,
                                 {k: n for k, (n, _lbl) in resolved.items()},
                                 progress_callback, labels=labels))
    return {"resolved": {f"{u}#{i}": n for (u, i), (n, _lbl) in resolved.items()},
            "resolved_keys": [[u, i, n, lbl] for (u, i), (n, lbl) in resolved.items()],
            "unresolved": still, "changed": changed}
