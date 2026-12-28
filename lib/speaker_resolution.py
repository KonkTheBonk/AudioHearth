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
import vault
from speaker_matching import FIRST_PERSON_ALIASES

# How much script is shown either side of the unresolved line, budgeted in
# CHARACTERS rather than in lines.
#
# A script line is not a unit of anything: measured over one book it runs from
# 1 word to 407, median 20, and a fixed +/-10 therefore bought a wildly varying
# amount of evidence. Spending a budget instead spends it where the evidence is
# thin -- many lines through rapid dialogue, fewer through dense narration --
# and that is measurably better at the job. Share of dialogue lines whose window
# contains at least one line naming a cast member, over 2,042 lines:
#
#     +/-10 lines   95.8%   median  502 words   p99 1212
#     +/-15 lines   98.0%   median  750 words   p99 1673
#     2400 chars    98.5%   median  857 words   p99  994
#
# Better coverage than +/-15 lines at 40% less at the tail, because the budget
# stops paying for narration the moment it has enough of it.
#
# CHARACTERS, not words, though the measurement above was taken in words (2400
# chars is ~450 words of this prose, at 5.38 chars/word). Words are a proxy for
# tokens that a line with few spaces defeats -- a stat block or a run of glyphs
# counts as one word and blows the real budget by an order of magnitude. Chars
# per token barely moves, so the budget bounds what it is actually there to
# bound, and MAX_PROMPT_TOKENS below stays a bug detector instead of a
# routinely-tripped alarm.
#
# There is deliberately NO upper bound in lines. A ceiling of 20 lines a side
# would bind on 32% of windows -- not a tail guard but a second, competing rule
# that quietly reverts a third of the calls to line-bounded windows. Nothing
# charges per line: the widest window in the book renders at ~1,750 tokens.
CONTEXT_CHARS = 2400

# Lines taken either side before the budget is consulted at all. The inverse
# pathology to a long window: a single 400-word narration line sitting next to
# the unresolved one would otherwise exhaust the budget by itself and leave the
# model one or two turns of alternation to reason from. It does not bind
# anywhere in the measured book -- every window there already reaches 10 lines a
# side -- which is exactly why it is cheap to keep.
MIN_CONTEXT_LINES = 4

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
# window costing ~1,150 tokens at the median and ~1,750 at its widest. Real ones
# measure 2,500-7,500. Anything far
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
        characters, vault.book_dir(vault_path, book_name) / "script")
    found = {}
    script_dir = vault.book_dir(vault_path, book_name) / "script"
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
            # narration line queued as a question. A first-person label ("I")
            # is routed to the Narrator by narration and never skipped.
            #
            # Third-person pronouns and bare titles ("SHE", "SIR") are NOT
            # excluded here, although they are from the label-level tools
            # (auto-assign, attaching a label): those bind a label to ONE
            # character for good, which misattributes every line it covers.
            # This pass decides each LINE from its passage, which is exactly
            # what a "she" line needs. Excluding them left narration skipping
            # 6 "SHE" lines that no tool would touch (2026-10-09).
            if speaker.upper() == "NARRATOR" or speaker.lower().strip() in FIRST_PERSON_ALIASES:
                continue
            hits.setdefault(speaker, []).append(i)
        for speaker, idx in hits.items():
            entry = found.setdefault(speaker, {"speaker": speaker, "count": 0,
                                               "units": set(), "passages": []})
            entry["count"] += len(idx)
            entry["units"].add(label)
            sizes = [len((l.get("text") or "").strip()) for l in lines]
            for start, end, marked in _merge_windows(idx, sizes):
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


def _window(sizes: list, i: int) -> tuple:
    """Inclusive (lo, hi) bounds of the context around line `i`.

    `sizes` is the character length of every line in the same sequence. Reach
    outward while the budget lasts, taking MIN_CONTEXT_LINES either side first
    regardless of what they cost. The floor lines still count against the
    budget, so a window that has already overspent on them stops immediately
    rather than compounding.
    """
    n = len(sizes)
    lo, spent = i, 0
    while lo > 0 and ((i - lo) < MIN_CONTEXT_LINES or spent + sizes[lo - 1] <= CONTEXT_CHARS):
        lo -= 1
        spent += sizes[lo]
    hi, spent = i, 0
    while hi < n - 1 and ((hi - i) < MIN_CONTEXT_LINES or spent + sizes[hi + 1] <= CONTEXT_CHARS):
        hi += 1
        spent += sizes[hi]
    return lo, hi


def _merge_windows(indices: list, sizes: list) -> list:
    """Collapse per-occurrence windows into contiguous (start, end, marked)
    spans. Two occurrences twenty lines apart share context; rendering both
    windows in full repeats it and invents a boundary that is not in the book.
    """
    spans = []
    for i in sorted(indices):
        lo, hi = _window(sizes, i)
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
        # The Narrator is not a candidate. Every marked line is DIALOGUE --
        # collect_unresolved skips narration outright -- so assigning one to the
        # Narrator gives a character's spoken words the narrating voice.
        #
        # It has to be removed rather than merely not chosen: the script-derived
        # presence map puts NARRATOR in every chapter (it is an exact speaker
        # match in all of them), so the row appeared marked "ALSO IN THIS
        # CHAPTER" on every single call, making it the most plausible-looking
        # name in the list. THE WARRIOR and THE STAFF MEMBER were both pulled
        # off correct answers onto it.
        if (c.get("name") or "").strip().lower() == "narrator":
            continue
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
        # The SAME budget collect_unresolved used. This cut can only ever see
        # what that one collected, so a narrower rule here silently clips every
        # window back down to whatever this one is.
        sizes = [len(l.get("text") or "") for l in lines]
        by_index = {l["index"]: n for n, l in enumerate(lines)}
        for line in lines:
            if not line["marked"]:
                continue
            pos = by_index[line["index"]]
            lo, hi = _window(sizes, pos)
            window = [dict(l, marked=(l["index"] == line["index"])) for l in lines[lo:hi + 1]]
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
    script_dir = vault.book_dir(vault_path, book_name) / "script"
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
    """Ask about ONE line.

    Returns {"resolved": {(unit, index): (name, label)}, "choice": {...}|None}.

    Two outcomes, deliberately separated. A confident answer is a `resolved`
    entry, pre-checked in the review panel. Anything the model would not commit
    to -- several candidates, or one it scores low -- becomes a `choice`: the
    options with their confidences, for a human to pick from or ignore. Neither
    is written without approval, but only the first is proposed as an answer.

    Discarding the undecided case entirely, as this used to, threw away the
    model's most useful output: "it is one of these two" is a real narrowing of
    a problem a human can finish in a second.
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
    empty = {"resolved": {}, "choice": None}
    if not answers:
        return empty

    known = {c.get("name") for c in characters
             if (c.get("name") or "").strip().lower() != "narrator"}
    index_of = speaker_matching.build_alias_index(characters)

    def canonical(name):
        """The cast name of an answer given as one of that character's aliases:
        asked about HANK, the model said "Hank", which is Quindolin's alias, and
        the answer was thrown away. Exact and unambiguous only."""
        name = str(name).strip()
        return name if name in known else index_of.get(speaker_matching._normalize(name), name)

    where = presence or {c.get("name"): set(c.get("chapters_present") or []) for c in characters}

    def admissible(name):
        """Same two checks a confident answer faces, applied to every option --
        an alternative offered to a human must not name someone who does not
        exist, or place them in a chapter they never appear in."""
        if name not in known:
            return False
        seen = where.get(name) or set()
        return not seen or unit in seen

    def report(msg):
        if progress_callback:
            progress_callback({"message": msg})

    for item in answers:
        if item.get("line") != index:
            continue                      # an answer about a line we did not ask
        name, why = item.get("name"), (item.get("why") or "").strip()
        conf = item.get("confidence")
        options = []
        if name:
            options.append({"name": canonical(name), "confidence": conf if isinstance(conf, (int, float)) else None})
        for alt in (item.get("alternatives") or []):
            if isinstance(alt, dict) and str(alt.get("name") or "").strip():
                c = alt.get("confidence")
                options.append({"name": canonical(alt["name"]),
                                "confidence": c if isinstance(c, (int, float)) else None})

        # The same person twice (by name and by alias) is one option.
        options = [o for n, o in enumerate(options) if o["name"] not in [p["name"] for p in options[:n]]]
        rejected = [o["name"] for o in options if not admissible(o["name"])]
        options = [o for o in options if admissible(o["name"])]
        for bad in rejected:
            report(f"  {label} -> REJECTED {bad!r} on line #{index}  -- not in the cast, "
                   f"or absent from {unit}")

        if not options:
            report(f"  {label} -> (unresolved) on line #{index}  -- {why or 'no decision'}")
            return empty

        # One option the model committed to is an answer. Anything else -- a
        # low score, or two candidates -- is a narrowing for a human to finish.
        top = options[0]
        if len(options) == 1 and (top["confidence"] is None or top["confidence"] >= MIN_CONFIDENCE):
            shown = f" [{top['confidence']}%]" if top["confidence"] is not None else ""
            report(f"  {label} -> {top['name']} on line #{index}{shown}  ({why})")
            return {"resolved": {(unit, index): (top["name"], label)}, "choice": None}

        listed = ", ".join(f"{o['name']} ({o['confidence']}%)" if o["confidence"] is not None
                           else o["name"] for o in options)
        report(f"  {label} -> undecided on line #{index}  -- {listed}  ({why})")
        return {"resolved": {},
                "choice": {"unit": unit, "index": index, "label": label,
                           "why": why, "options": options}}
    return empty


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
    presence = speaker_matching.build_presence(characters, vault.book_dir(vault_path, book_name) / "script")
    todo = [o for e in entries for o in occurrences(e)]
    if not todo:
        report("No unresolved speakers -- nothing to do.")
        return {"resolved": {}, "resolved_keys": [], "choices": [], "unresolved": [],
                "changed": {"lines": 0, "units": []}}

    # Every slot the enabled cards serve, as in every other stage. It was 1
    # unless the caller named a preset, and the UI stopped naming one when its
    # preset menus went: 19 lines ran one by one beside 9 workers (2026-12-28).
    n_workers = max(1, min(workers or llm.parallel_slots(model), len(todo)))
    report(f"{len(entries)} unresolved label(s) covering {len(todo)} line(s); "
           f"one call per line across {n_workers} worker(s), full cast and "
           f"+/-{CONTEXT_CHARS} characters of script either side.",
           current=0, total=len(todo))

    resolved = {}
    choices = []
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
                answer = {"resolved": {}, "choice": None}
            with lock:
                resolved.update(answer.get("resolved") or {})
                if answer.get("choice"):
                    choices.append(answer["choice"])
                done += 1
                seen = done
            report(f"{seen}/{len(todo)} line(s) considered", current=seen, total=len(todo))

    # A label counts as still unresolved only if NO occurrence of it was
    # answered -- a label split between two speakers is partly resolved, and
    # reporting it as untouched would hide exactly the case worth seeing.
    answered = {lbl for (_u, _i), (_n, lbl) in resolved.items()} | {c["label"] for c in choices}
    still = [e["speaker"] for e in entries if e["speaker"] not in answered]
    report(f"Identified {len(resolved)} line(s) outright"
           + (f", {len(choices)} more narrowed to a shortlist" if choices else "")
           + f", across {len(answered)} of {len(entries)} label(s). "
           f"{len(still)} label(s) left for the generic-voice path.")

    changed = ({"lines": 0, "units": []} if dry_run else
               apply_resolutions(vault_path, book_name,
                                 {k: n for k, (n, _lbl) in resolved.items()},
                                 progress_callback, labels=labels))
    return {"resolved": {f"{u}#{i}": n for (u, i), (n, _lbl) in resolved.items()},
            "resolved_keys": [[u, i, n, lbl] for (u, i), (n, lbl) in resolved.items()],
            "choices": sorted(choices, key=lambda c: (c["label"], c["index"])),
            "unresolved": still, "changed": changed,
            "splits": splits(todo, resolved, choices)}


def splits(todo: list, resolved: dict, choices: list) -> list:
    """Labels that came back two ways inside one unit: [{"unit", "label",
    "lines": [{"index", "name"}]}], name None for a line left to the generic
    voice and "?" for one waiting on a shortlist pick (#27).

    Every line is asked on its own, deliberately -- it is how CREW MEMBER
    became Barrett on two lines and Smit on a third. The price: JAILOR came
    back as The Elite Soldier on two lines and undecided on four, and applying
    that gives one person two voices in one conversation. The review listed
    lines one by one, so nothing showed it. A label that really covers two
    speakers is a split too; either way it is worth a look."""
    pending = {(c["unit"], c["index"]) for c in choices}
    groups = {}
    for o in todo:
        key = (o["unit"], o["index"])
        name = resolved[key][0] if key in resolved else "?" if key in pending else None
        groups.setdefault((o["unit"], o["speaker"]), []).append({"index": o["index"], "name": name})
    return [{"unit": unit, "label": label, "lines": sorted(lines, key=lambda l: l["index"])}
            for (unit, label), lines in sorted(groups.items())
            if len({l["name"] for l in lines}) > 1]
