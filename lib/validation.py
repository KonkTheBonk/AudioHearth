"""Semantic checks on what the model returned, beyond "is it a list".

Every silent failure this project has hit produced output that parsed
cleanly and was wrong: a clustering pass that returned one cluster per note,
an m4b with a valid but misread timescale, a chunking pass that dropped whole
speeches. Type checking is orthogonal to all of them -- see issue #17.

The checks here are deliberately about *invariants the pipeline owns*, not
about whether the model did a good job. "The output must account for the
input text" is checkable and its violation is always a defect. "Is this the
right speaker" is not, and is left to the human review surfaces.
"""
import difflib
import re

# Prose words only. A chunk legitimately expands notation into speech -- the
# prompt asks for "exactly what the TTS voice says", so "600s 68/100" becoming
# "six hundred seconds, sixty eight out of one hundred" is correct, not a
# violation. Tokens containing digits are therefore excluded from both sides
# rather than being counted as mismatches.
_WORD = re.compile(r"[a-z0-9']+")


def prose_words(text: str) -> list:
    return [w for w in _WORD.findall((text or "").lower().replace("’", "'"))
            if not any(ch.isdigit() for ch in w)]


# Longest run of consecutive source words allowed to be absent from the
# output. Calibrated on a real 58-unit book: the median longest gap is 2
# words (punctuation and normalisation noise) and genuine dropped dialogue
# ran 18-29. Eight sits clear of the noise floor and well under any real
# drop observed.
MAX_MISSING_RUN = 8

# A chunk that comes back far shorter than its source has lost something even
# if no single run trips the check above.
MIN_COVERAGE = 0.80


def missing_runs(source: str, produced: str) -> list:
    """Runs of source prose words absent from `produced`, longest first.

    Uses an alignment rather than set membership: a word can legitimately
    appear elsewhere while this occurrence is missing, and only position
    tells them apart.
    """
    src, out = prose_words(source), prose_words(produced)
    if not src:
        return []
    gaps = []
    for tag, i1, i2, _j1, _j2 in difflib.SequenceMatcher(None, src, out, autojunk=False).get_opcodes():
        if tag in ("delete", "replace") and i2 > i1:
            gaps.append(" ".join(src[i1:i2]))
    return sorted(gaps, key=lambda g: -len(g.split()))


# Rewrite pass (issue #46). A rewrite REPLACES words all the time -- "HP" ->
# "Hit Points", a dialect line spelled out in plain English -- so what is
# checked is words removed with nothing in their place. Measured on the live
# Brightblade patches: every lossy entry drops 5+ words, every legitimate one
# (444) drops at most 4.
REWRITE_MAX_DROP = 4
# A rewrite that reads far more like the NEXT or previous line than its own
# was returned under the wrong index (3 of the 10 lossy Brightblade entries).
REWRITE_NEIGHBOUR_RATIO = 0.5
REWRITE_NEIGHBOUR_MARGIN = 0.3


def _word_ratio(a: list, b: list) -> float:
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio() if (a or b) else 1.0


def rewrite_problems(before: str, after: str, neighbours=()) -> list:
    """Problems with one rewritten line; [] means it may be applied.

    `neighbours` are the texts of the lines either side, for catching an
    answer filed under the wrong index."""
    src, out = prose_words(before), prose_words(after)
    problems = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, src, out, autojunk=False).get_opcodes():
        lost = (i2 - i1) if tag == "delete" else (i2 - i1) - (j2 - j1) if tag == "replace" else 0
        if lost > REWRITE_MAX_DROP:
            problems.append(f"drops {lost} words: \"{' '.join(src[i1:i2])[:100]}\"")
            break
    own = _word_ratio(src, out)
    for neighbour in neighbours:
        other = _word_ratio(prose_words(neighbour), out)
        if other >= REWRITE_NEIGHBOUR_RATIO and other > own + REWRITE_NEIGHBOUR_MARGIN:
            problems.append("reads like a neighbouring line, not its own")
            break
    return problems


# A Breeze stage direction is a sentence for a voice actor, not a paragraph.
# The prompt asks for at most 25 words; past this it is describing the scene.
DIRECTION_MAX_WORDS = 40


def direction(value) -> list:
    """Validate a script line's Breeze `direction`. Absent (None) or "" is not
    a problem here -- scripts chunked before it existed have none, and older
    chunking left most narration "" on purpose; narration gives such a line a
    fallback direction and Extend to Breeze can give it its own. Returns
    problems."""
    if value is None:
        return []
    if not isinstance(value, str):
        return [f"direction is {type(value).__name__}, expected text"]
    words = len(value.split())
    if words > DIRECTION_MAX_WORDS:
        return [f"direction runs {words} words (max {DIRECTION_MAX_WORDS})"]
    return []


def chunk_lines(payload, chunk_text: str) -> list:
    """Validate one scene-chunking response. Returns problems; [] means fine.

    Shape first, then coverage. Shape failures make the coverage numbers
    meaningless, and reporting both at once buries the cause.
    """
    problems = []
    if not isinstance(payload, list):
        return [f"expected a list of lines, got {type(payload).__name__}"]
    if not payload:
        return ["returned no lines at all for a non-empty chunk"] if chunk_text.strip() else []

    for i, line in enumerate(payload):
        if not isinstance(line, dict):
            problems.append(f"line {i} is {type(line).__name__}, not an object")
            continue
        if not str(line.get("speaker") or "").strip():
            problems.append(f"line {i} has no speaker")
        if not str(line.get("text") or "").strip():
            problems.append(f"line {i} has no text")
    if problems:
        return problems

    produced = " ".join(str(l.get("text") or "") for l in payload)
    src_n = len(prose_words(chunk_text))
    if src_n:
        covered = len(prose_words(produced))
        if covered / src_n < MIN_COVERAGE:
            problems.append(f"output covers only {covered}/{src_n} prose words "
                            f"({covered / src_n:.0%}) of the chunk")
        gaps = missing_runs(chunk_text, produced)
        if gaps and len(gaps[0].split()) > MAX_MISSING_RUN:
            problems.append(f"{len(gaps[0].split())} consecutive words missing from the output: "
                            f"\"{gaps[0][:120]}\"")
    return problems


def cluster_partition(clusters, notes) -> list:
    """Validate Phase B1. Returns problems; [] means fine.

    The failure this exists for: B1 returned 501 clusters for 501 notes, one
    per note, which is a valid partition and a meaningless clustering. Every
    schema check passed and the cast came out at 539 entries for 116 people.
    """
    problems = []
    if not isinstance(clusters, list):
        return [f"expected a list of clusters, got {type(clusters).__name__}"]
    if not clusters:
        return ["returned no clusters"]

    n = len(notes)
    seen = set()
    for i, c in enumerate(clusters):
        if not isinstance(c, dict):
            problems.append(f"cluster {i} is {type(c).__name__}, not an object")
            continue
        members = c.get("members")
        if not isinstance(members, list) or not members:
            problems.append(f"cluster {i} ({c.get('canonical_name')!r}) has no members")
            continue
        for m in members:
            if not isinstance(m, int) or not (0 <= m < n):
                problems.append(f"cluster {i} references note {m!r}, which does not exist")
            else:
                seen.add(m)
    if problems:
        return problems

    # Degeneracy: one cluster per note means nothing was merged. Distinct
    # from "some notes were missed", which repair_cluster_coverage handles.
    if n >= 20 and len(clusters) >= n * 0.9:
        problems.append(f"{len(clusters)} clusters for {n} notes -- nothing was merged, "
                        f"which is a failed clustering rather than a book with no repeated characters")
    return problems


def extracted_characters(payload) -> list:
    """Validate one Phase A extraction response. Returns problems; [] is fine.

    Deliberately shape-only. An empty list is a VALID result -- a passage of
    pure description genuinely contains no characters -- and the caller must
    keep that distinguishable from "every attempt failed", which it signals
    with None. Conflating the two once cached five failed units as "done with
    0 characters", skipping them on every later run including the one that
    fixed the cause. So a thin response is reported by the caller, never
    rejected here.
    """
    if not isinstance(payload, list):
        return [f"expected a list of characters, got {type(payload).__name__}"]
    problems = []
    seen = set()
    for i, c in enumerate(payload):
        if not isinstance(c, dict):
            problems.append(f"entry {i} is {type(c).__name__}, not an object")
            continue
        name = str(c.get("name") or c.get("character") or "").strip()
        if not name:
            problems.append(f"entry {i} has no name")
            continue
        key = name.lower()
        if key in seen:
            # One response listing the same person twice means the model is
            # enumerating mentions rather than characters; the duplicates
            # would become separate notes and separate B1 clusters.
            problems.append(f"{name!r} appears more than once in a single response")
        seen.add(key)
        problems += _accent_problem(c, repr(name))
    return problems


# What a model writes when it means "no accent". Normalized to None rather
# than rejected: retrying a whole extraction because it spelled null as
# "none" would cost a call and change nothing.
_NO_ACCENT = {"", "none", "null", "unknown", "n/a", "na", "no accent", "neutral", "standard"}


def normalize_accent(value):
    """An accent phrase, or None. Raises ValueError for a value that is not
    text at all -- that is a malformed response, not an absent accent."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"accent is {type(value).__name__}, expected text or null")
    value = " ".join(value.split())
    return None if value.lower().strip(" .") in _NO_ACCENT else value


def _accent_problem(payload: dict, where: str) -> list:
    try:
        normalize_accent(payload.get("accent"))
    except ValueError as e:
        return [f"{where}: {e}"]
    return []


# Breeze voice design: the description IS the voice, so a runaway paragraph or
# an empty string is a broken voice, not a stylistic choice. Upstream's own
# examples are one sentence; the prompts ask for at most 60 words.
BREEZE_DESIGN_MAX_WORDS = 90


# A voice is designed ONCE and used for every line, so a description that
# depends on the situation ("a slight stammer when moved by affection", "can
# shift between pride and shock") is one neither TTS engine can act on -- it
# either ignores the condition or bakes the exception into every line. The
# prompts forbid it; this catches what slips through, as a retry.
_SITUATIONAL = re.compile(
    r"\b(occasionally|sometimes|at times|whenever|when|can shift|shifts? between|shifting between|"
    r"capable of|tends? to|often|typically|usually)\b", re.IGNORECASE)


def situational(text) -> list:
    """The situational or frequency phrases in a voice description, lowercased."""
    return [m.group(0).lower() for m in _SITUATIONAL.finditer(text or "")]


def breeze_design(text) -> list:
    """Validate a Breeze voice-design description. Returns problems."""
    if not isinstance(text, str) or not text.strip():
        return ["breeze_design is empty -- a design description is the whole voice"]
    words = len(text.split())
    if words > BREEZE_DESIGN_MAX_WORDS:
        return [f"breeze_design runs {words} words (max {BREEZE_DESIGN_MAX_WORDS}) -- a voice "
                f"description, not a character sketch"]
    found = situational(text)
    if found:
        return [f"breeze_design depends on the situation ({', '.join(found)}) -- a voice is one fixed sound"]
    return []


def consolidated_profile(payload) -> list:
    """Validate one Phase B2 consolidation. Returns problems; [] is fine.

    A profile with no name cannot be written -- write_final_character_note
    keys the page on it -- so an unnamed profile silently becomes a file
    called "None.md" or collides with another. Cheap to catch here.
    """
    if not isinstance(payload, dict):
        return [f"expected a profile object, got {type(payload).__name__}"]
    problems = []
    if not str(payload.get("name") or "").strip():
        problems.append("profile has no name")
    aliases = payload.get("aliases")
    if aliases is not None and not isinstance(aliases, list):
        problems.append(f"aliases is {type(aliases).__name__}, expected a list")
    problems += _accent_problem(payload, "profile")
    return problems


# A unit this large with no characters at all is worth a human's attention,
# but is NOT rejected -- see extracted_characters. Travel and description
# passages legitimately have none, and failing them would burn retries and
# then mark a good unit as failed.
SUSPICIOUS_EMPTY_UNIT_WORDS = 2000


def verification_issues(payload, chapter_count: int) -> list:
    """Validate a chapter-verification response. Returns problems; [] is fine.

    Advisory output -- the caller shows it to a human and changes nothing on
    its own -- so this only checks that the shape can be displayed, and that
    an index, where given, refers to a chapter that exists. A malformed index
    is worse than useless here: it sends the reader to the wrong chapter to
    look for a problem that was reported about a different one.

    An empty list is the normal, healthy answer: no issues found.
    """
    if not isinstance(payload, list):
        return [f"expected a list of issues, got {type(payload).__name__}"]
    problems = []
    for i, item in enumerate(payload):
        if not isinstance(item, dict):
            problems.append(f"issue {i} is {type(item).__name__}, not an object")
            continue
        if not str(item.get("issue") or "").strip():
            problems.append(f"issue {i} has no description")
        idx = item.get("index")
        if idx is not None and not (isinstance(idx, int) and 1 <= idx <= chapter_count):
            problems.append(f"issue {i} points at chapter {idx!r}, which does not exist "
                            f"(1-{chapter_count})")
    return problems


# Names differing only in punctuation, case or spacing are the same person.
# Curly vs straight apostrophes are the live case: a cast carried both
# "T'lek" and "T’lek", and "Cai'Amanth a-Ull" beside "Cai’Amanth a-Ull", as
# four separate identities with separate notes and separate voices.
_APOSTROPHES = str.maketrans({"’": "'", "ʼ": "'", "‘": "'", "`": "'"})


def normalized_name(name: str) -> str:
    return " ".join(str(name or "").translate(_APOSTROPHES).lower().split())


def name_variants(names) -> list:
    """Report names that normalize to the same string. [] means fine.

    Not a fuzzy-match check: "Jax" and "Jax Sanguis" are different granularity
    and may both be legitimate. This only reports pairs that are identical
    once punctuation and case are set aside, where being separate entries is
    never correct.
    """
    groups = {}
    for name in names:
        if str(name or "").strip():
            groups.setdefault(normalized_name(name), []).append(name)
    return [f"{sorted(variants)} are the same name written differently"
            for variants in groups.values() if len(set(variants)) > 1]


def cast_notes(cast_names, note_stems, to_stem, exempt=(), return_orphans: bool = False) -> list:
    """Reconcile the cast against the consolidated notes. [] means fine.

    Phase B2 writes one Characters/<name>.md per consolidated cluster and puts
    that same profile into characters.json, so the two are 1:1 by
    construction and any divergence is a defect.

    Both directions matter, and each has been observed:

      - a cast entry with no note is an identity carried forward from an
        older run that this pass never re-derived and never validated. Five
        were found on a live book, including a duplicate of a real character
        whose aliases then collided with the original's and got excluded as
        ambiguous, silently breaking matching for the character that WAS
        correct.

      - a note with no cast entry is worse, because it is not inert: B2's
        skip_existing path looks the note up by filename and returns the
        STORED profile when its member hash matches. An orphan note is a
        dormant identity that resurrects the moment a cluster takes its name
        again. Fifty-two were found beside a 66-entry cast, spanning three
        labelling generations.

    `to_stem` is the caller's filename-safe transform (character_modeling's
    _safe_filename) -- passed in rather than imported so this module stays
    free of pipeline dependencies. `exempt` skips names legitimately without
    a note; ensure_narrator pins a default Narrator that Phase A/B never
    extract, so it has no note by design. `return_orphans` returns just the
    orphan notes' stems instead (what the repair acts on, by the same rule).
    """
    problems = []
    skip = {normalized_name(n) for n in exempt}
    stems = set(note_stems)
    wanted = {}
    for name in cast_names:
        if normalized_name(name) in skip:
            continue
        wanted[to_stem(name)] = name

    # A cast entry and a note that differ only in punctuation are one person
    # split in two, which otherwise surfaces as an unrelated missing note AND
    # an unrelated orphan note -- two reports pointing away from the cause.
    # Live: cast "Cai'Amanth a-Ull" beside note "Cai’Amanth a-Ull".
    by_norm = {}
    for stem in stems:
        by_norm.setdefault(normalized_name(stem), []).append(stem)
    paired = set()
    for stem, name in sorted(wanted.items()):
        if stem in stems:
            continue
        twins = [s for s in by_norm.get(normalized_name(stem), []) if s != stem]
        if twins:
            paired.update(twins)
            problems.append(f"cast entry {name!r} and note {twins[0]!r} are the same name "
                            f"written differently -- one identity split in two")
        else:
            problems.append(f"cast entry {name!r} has no Characters/{stem}.md -- "
                            f"carried forward from an earlier run, not derived by this one")
    orphans = sorted(stems - set(wanted) - paired)
    if return_orphans:
        return orphans
    if orphans:
        shown = ", ".join(orphans[:10]) + (" ..." if len(orphans) > 10 else "")
        problems.append(f"{len(orphans)} note(s) with no cast entry, which B2's "
                        f"skip_existing will resurrect by name: {shown}")
    problems.extend(name_variants(cast_names))
    return problems
