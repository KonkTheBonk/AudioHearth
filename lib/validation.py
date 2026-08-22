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
    return problems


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
