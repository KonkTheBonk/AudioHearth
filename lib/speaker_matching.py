"""Resolve raw script speaker labels (from scene-chunking's `speaker` field)
against a cast's canonical name+aliases from characters.json.

Speaker labels in script output aren't fully canonicalized -- e.g. Sir
Roger de Toumeville appears as "SIR ROGER DE TOUMEVILLE", "SIR ROGER DE
TOUMEVILE" (typo), "SIR ROGER", and "SIR ROGER DETOUMEVILLE" (missing
space) across different chunks. build_alias_index()/match_speaker() resolve
these before any per-character grouping, so evidence (or, in the TTS
pipeline, a synthesis call) isn't silently lost to formatting drift.

Extracted from identify_character_emotions.py (its original use: grouping
script instructs by character) so chapter_clone_from_pack.py can resolve
`speaker` the same validated way, instead of duplicating the collision-
detection logic below.
"""
import json
import re
import vault
from collections import defaultdict
from difflib import get_close_matches
from pathlib import Path

FUZZY_MATCH_CUTOFF = 0.85

# The fuzzy tier only applies to strings this long. Short words sit densely
# in edit space -- plenty of unrelated real words are one edit apart -- while
# long proper nouns are sparse, so a near-match is overwhelmingly a typo.
# Measured on a real book: "drider" (a creature) vs the alias "rider" scores
# 0.909 and is a DIFFERENT WORD, while "toumevile" vs "toumeville" scores
# 0.947 and is the typo this tier exists for. Nothing separates those two by
# ratio alone without tuning to one example; length does separate them, and
# it is the property that actually explains why one is a typo.
FUZZY_MIN_LENGTH = 8

# Generic aliases -- pronouns, and period-appropriate forms of address --
# can't disambiguate WHICH character is speaking -- 15 of one test book's 25
# characters all list "he" as an alias. Indexing them caused a real bug: two
# characters sharing an alias meant whichever came later in characters.json
# silently overwrote the earlier one's entry, so speaker labels having
# nothing to do with either character matched by accident (a raw label like
# "THE COMMANDER" contains "he" as a substring). Confirmed as more than a
# theoretical risk beyond "he": "the captain" is literally shared by both
# Sir Roger de Toumeville and a separate character named The Captain in
# that cast, and "the wersgor" by both of that book's alien characters.
# Excluded from the index entirely rather than guarded some other way,
# since there's no length threshold that makes a short generic title any
# more reliable than a bare pronoun -- "knight" isn't shared twice in any
# one cast yet, but a cast with several knighted characters would make it
# exactly as unreliable as a key.
# First-person pronouns as a raw script speaker tag mean "whichever
# character is narrating in first person at this point" -- not one fixed
# identity, and shifts scene to scene. Broken out from GENERIC_ALIASES (below)
# as its own set so narration.py can route these specifically to the
# Narrator as a pragmatic fallback (explicit user decision) rather than
# lumping them in with third-person pronouns/honorifics, which stay dropped
# if they ever somehow show up as a raw speaker tag.
FIRST_PERSON_ALIASES = {"i", "me", "my", "mine", "myself"}

GENERIC_ALIASES = {
    # Personal pronouns (subject/object/possessive/reflexive). First-person
    # was missing entirely until found live -- it only got excluded on the
    # rare book where two different characters happened to collide on
    # listing it as their own alias ("I" claimed by both Jack Sanguis and
    # Thomas in this project's own test book), leaving it free to silently
    # attach to whichever single character happened to list it in any book
    # where the collision never occurred.
    *FIRST_PERSON_ALIASES,
    "he", "him", "his", "himself", "she", "her", "hers", "herself",
    "it", "its", "itself", "they", "them", "their", "theirs", "themselves",
    "we", "us", "our", "ours", "you", "your", "yours",
    # Period-appropriate forms of address -- generic honorifics that could
    # apply to any character holding the relevant rank/relationship, not a
    # specific identifier.
    "my lord", "my lady", "my liege", "my master", "sire",
    "your grace", "his grace", "her grace", "your excellency",
    "your highness", "your majesty", "your lordship", "your ladyship",
    "milord", "milady", "sir", "madam", "mistress", "master", "knight",
}

# Minimum alias length to use in substring matching (defense in depth beyond
# the GENERIC_ALIASES stoplist -- any other short/generic alias that slips
# through would otherwise match as a substring of many unrelated labels).
MIN_SUBSTRING_ALIAS_LENGTH = 4

# The containment tier requires the LABEL to be this long too, which blocked a
# legitimate short first name: "JAX" normalizes to `jax`, three characters, so
# it never reached the tier at all -- even though `jax` is a leading whole token
# of `jaxsanguis` and matches on the "a character's own NAME outranks
# everything" path. On a real book that left 210 lines of the protagonist
# unresolved, and a 210-occurrence label overflows the model's context outright,
# so the second pass could not rescue it either.
#
# Relaxed for NAME keys only, and only to three characters. An alias still needs
# four: aliases are where the junk lives ("the guard captain" contributing
# `guard`), whereas a character's own name is the strongest key in the index.
# The presence gate backstops it -- a short-name match into a chapter the
# character never appears in is refused like any other inexact match.
MIN_LABEL_LENGTH_FOR_ALIAS = 4
MIN_LABEL_LENGTH_FOR_NAME = 3


# build_alias_index() runs many times per request -- once per chapter inside
# resolve_chapter_units, again inside chapter_status, again per tally -- and
# it used to print its collision report on every one of them. A single QC
# pass over 61 chapters produced 2,486 lines of identical warnings out of
# 2,584 total, burying every other message the pipeline emitted.
#
# The report itself is worth keeping: it names aliases that were dropped, and
# a dropped alias is why some speaker later fails to resolve. So it is
# deduplicated by content rather than silenced. A collision is reported the
# first time it is seen and never again, and a genuinely NEW collision (the
# cast changed) still prints, because the key includes what collided with
# what. Bounded by the number of distinct collisions a cast can have.
_reported_collisions = set()


def _report_once(key: str, message: str) -> None:
    if key in _reported_collisions:
        return
    _reported_collisions.add(key)
    print(message)


def _normalize(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _tokens(s: str) -> tuple:
    """Word tokens, lowercased, punctuation dropped -- "Sir Roger's" ->
    ("sir", "roger", "s").

    _normalize() deliberately squashes spaces out so a label that lost one
    ("SIR ROGER DETOUMEVILLE") still matches exactly. The cost is that the
    result has no word boundaries left, which is what made the substring
    tier below match `rider` inside `drider` and `father` inside
    `grandfather`. Both forms are kept: squashed for exact/fuzzy matching,
    tokenized for containment.
    """
    return tuple(re.sub(r"[^a-z0-9]+", " ", s.lower()).split())


def _is_subsequence(needle: tuple, haystack: tuple) -> bool:
    """Is `needle` a CONTIGUOUS run of whole tokens inside `haystack`?

    This is the whole fix for the substring tier. "parvus" inside
    ("brother", "parvus") is a real alias match and must still resolve;
    "rider" inside "drider" is a coincidence of letters and must not.
    Comparing token runs rather than characters is what separates them.
    """
    if not needle or len(needle) > len(haystack):
        return False
    return any(haystack[i:i + len(needle)] == needle
               for i in range(len(haystack) - len(needle) + 1))


class AliasIndex(dict):
    """normalized key -> canonical name, plus the tokenized form of each key.

    A dict subclass rather than a new type so every existing use (`key in
    index`, `index[key]`, `index.items()`, `get_close_matches(..., index)`)
    keeps working untouched -- only match_speaker() reads `.tokens`.

    `sources` is {normalized key: the original name/alias text it came
    from}, which is the only place the word boundaries still exist by the
    time the key has been normalized.
    """

    def __init__(self, mapping: dict, sources: dict = None, ambiguous: dict = None,
                 name_keys: set = None):
        super().__init__(mapping)
        sources = sources or {}
        self.tokens = {key: _tokens(sources.get(key, key)) for key in mapping}
        # Which keys came from a character's own `name` rather than an alias.
        # build_alias_index already treats names as outranking aliases; this
        # carries that rank forward to match time, where it decides an
        # alias-collision veto that a name match should override.
        self.name_keys = name_keys or set()
        # Aliases build_alias_index REFUSED to index because two or more
        # characters claim them. Kept rather than discarded: a label that
        # matches one of these is ambiguous no matter which longer alias it
        # also happens to fit. "the creature" is claimed by two characters,
        # so a bare "CREATURE" must not quietly resolve through one of
        # them's longer "the creature of power".
        self.ambiguous = ambiguous or {}
        self.ambiguous_tokens = {key: _tokens(sources.get(key, key)) for key in self.ambiguous}


# The names a character owns because the USER said so -- merged into it, or
# attached to it in Step 2 -- kept on the character beside `aliases`.
CLAIMED = "claimed_aliases"


def claims(characters: list) -> dict:
    """{normalized alias: character name} for the names the user gave someone.

    A claim beats another character's alias of the same text and the generic
    stoplist. Without it a merge could UNNAME its lines: "Hank" was merged into
    Quindolin, one chapter's note had also put "Hank" on Ronald's aliases, and
    all 19 HANK lines matched nobody (2026-12-28). It counts only while the
    alias is still on the character, so removing the alias withdraws it; a
    claim two characters hold decides nothing.
    """
    owners = defaultdict(set)
    for c in characters:
        held = {_normalize(a) for a in c.get("aliases") or []}
        for alias in c.get(CLAIMED) or []:
            norm = _normalize(alias)
            if norm and norm in held:
                owners[norm].add(c.get("name"))
    return {norm: next(iter(who)) for norm, who in owners.items() if len(who) == 1}


def claim(characters: list, target: dict, names: list) -> None:
    """Give `names` to `target` (one of `characters`), in place: as aliases, and
    as its own by the user's choice. The latest choice wins, so an earlier claim
    of the same name on someone else is dropped (their alias stays)."""
    wanted = {_normalize(n): n for n in names if n and _normalize(n)}
    aliases = list(target.get("aliases") or [])
    held = {_normalize(a) for a in aliases}
    target["aliases"] = aliases + [n for norm, n in wanted.items() if norm not in held]
    mine = list(target.get(CLAIMED) or [])
    held = {_normalize(a) for a in mine}
    mine += [n for norm, n in wanted.items() if norm not in held]
    if mine:
        target[CLAIMED] = mine
    keys = {_normalize(a) for a in mine}
    for other in characters:
        if other is not target and other.get(CLAIMED):
            other[CLAIMED] = [a for a in other[CLAIMED] if _normalize(a) not in keys]


def classify_aliases(characters: list) -> dict:
    """{character name: {"names": [...], "descriptors": [...]}} for the cast.

    `characters.json` records both kinds of thing in one `aliases` list, and
    they behave completely differently (issue #20). A NAME is exclusive --
    exactly one character answers to "Jax", so matching on it is safe. A
    DESCRIPTOR is not: "the tiny form" is true of both Oracle and Seneschal,
    and in a book with a race of small blue people it would be true of dozens.
    Matching on one identifies nobody.

    Descriptors are still worth keeping. Identity in prose is conjunctive:
    one property fits many, several together fit few, and the scene settles
    the rest. "The tiny blue one afraid of the water" is a name spelled out in
    properties when no other character holds all four. So they are separated,
    not discarded.

    Two signals, both derived from the data rather than from word shape:

      * an entry claimed by more than one character is a descriptor by
        demonstration -- the cast itself proves it is not exclusive;
      * anything in GENERIC_ALIASES ("sir", "he", "my lord") is true of
        nearly everyone and narrows nothing, so it is neither.

    This is a floor, not a complete answer: a descriptor only one character
    happens to claim ("little wisp" here) still reads as a name. B2 sees each
    character's full note set and can judge those; this needs no model and
    works on a cast that has already been written.
    """
    # Ownership is compared on the bare noun phrase: "wisp", "the wisp" and
    # "a wisp" are one word wearing different hats, and comparing them
    # literally split them across the two buckets -- "the wisp" was shared
    # (descriptor) while "wisp" looked exclusive (name), for the same
    # character. Articles carry no identity.
    def bare(a):
        return re.sub(r"^(?:the|a|an)\s+", "", (a or "").strip().lower())

    owners = {}
    for c in characters:
        for a in (c.get("aliases") or []):
            key = bare(a)
            if key:
                owners.setdefault(key, set()).add(c.get("name"))

    claimed = claims(characters)
    out = {}
    for c in characters:
        names, descriptors = [], []
        for a in (c.get("aliases") or []):
            key = bare(a)
            if key and a != c.get("name") and claimed.get(_normalize(a)) == c.get("name"):
                names.append(a)
                continue
            if not key or a == c.get("name") or (a or "").strip().lower() in GENERIC_ALIASES:
                continue
            (descriptors if len(owners.get(key, ())) > 1 else names).append(a)
        # An explicit `descriptors` field, once B2 writes one, is authoritative
        # -- the model judged it with the notes in hand, which this cannot.
        for d in (c.get("descriptors") or []):
            if d not in descriptors:
                descriptors.append(d)
                if d in names:
                    names.remove(d)
        out[c.get("name")] = {"names": names, "descriptors": descriptors}
    return out


def characters_matching_all(characters: list, descriptors: list) -> list:
    """Every character to whom ALL of `descriptors` apply.

    The conjunctive half of identification: each descriptor alone may fit
    dozens, the intersection fits few. Returns [] when nothing matches every
    one, and callers must treat several survivors as "not identified" rather
    than picking among them -- a descriptor fitting two characters plus a
    guess puts one character's words in the other's voice.
    """
    wanted = {(d or "").strip().lower() for d in descriptors if (d or "").strip()}
    if not wanted:
        return []
    hits = []
    for c in characters:
        held = {(a or "").strip().lower() for a in (c.get("aliases") or [])}
        held |= {(d or "").strip().lower() for d in (c.get("descriptors") or [])}
        held.add((c.get("name") or "").strip().lower())
        if wanted <= held:
            hits.append(c.get("name"))
    return hits


def build_alias_index(characters: list) -> dict:
    """normalized(name or alias) -> canonical character name.

    A character's own `name` always wins, unfiltered -- e.g. "His Grace" and
    "The Captain" can both be characters' actual canonical names in a cast,
    not generic honorifics someone happens to call them, even when those
    exact strings are also in GENERIC_ALIASES / collide with another
    character's alias. Names take priority specifically so that doesn't
    wipe out a character's own matchability.

    `aliases` get two layers of protection against the collision bug found
    above: the static GENERIC_ALIASES stoplist catches known-generic
    categories (pronouns, honorifics) even before a collision is visible,
    and duplicate-claim detection catches any other alias actually shared
    by more than one character, regardless of category, rather than letting
    whichever character comes later in characters.json silently win.

    A name the user gave a character (claims()) passes both: it is that
    character's, whoever else lists it.
    """
    index = {}
    sources = {}  # normalized key -> the text it came from, which still has spaces
    name_owners = defaultdict(set)
    for c in characters:
        norm = _normalize(c["name"])
        if norm:
            name_owners[norm].add(c["name"])
            sources.setdefault(norm, c["name"])
    for norm, owners in name_owners.items():
        if len(owners) > 1:
            _report_once(f"name:{norm}:{sorted(owners)}",
                         f"  [alias index] name {norm!r} claimed by {sorted(owners)} -- real duplicate, needs manual review")
            continue
        index[norm] = next(iter(owners))

    claimed = {norm: who for norm, who in claims(characters).items() if norm not in name_owners}
    for c in characters:
        for alias in c.get("aliases") or []:
            if claimed.get(_normalize(alias)) == c.get("name"):
                sources.setdefault(_normalize(alias), alias)
    index.update(claimed)

    alias_claims = defaultdict(set)
    for c in characters:
        for alias in c.get("aliases") or []:
            if alias.lower().strip() in GENERIC_ALIASES:
                continue
            norm = _normalize(alias)
            if norm and norm not in index:  # a name, or the user's choice, already has this key -- it wins
                alias_claims[norm].add(c["name"])
                sources.setdefault(norm, alias)

    ambiguous = {}
    for norm, owners in alias_claims.items():
        if len(owners) > 1:
            _report_once(f"alias:{norm}:{sorted(owners)}",
                         f"  [alias index] alias {norm!r} claimed by {sorted(owners)} -- excluded, ambiguous")
            ambiguous[norm] = sorted(owners)
            continue
        index[norm] = next(iter(owners))
    return AliasIndex(index, sources, ambiguous, set(name_owners) & set(index))


def build_presence(characters: list, script_dir: Path = None) -> dict:
    """{character name: set of unit labels they are known to be in}.

    Phase A's `chapters_present` alone is NOT sufficient. Measured on a real
    book, 9 of 46 characters speak in a chapter Phase A never recorded --
    Hephaestus is named outright in the script of Book 1 21 and his
    chapters_present omits it. Gating on that alone would reject the correct
    answer there while admitting a wrong one, which is worse than not gating.

    So the script is folded in as well, counting only EXACT name/alias matches.
    Exactness is what keeps this from being circular: those matches never
    consult the gate, so nothing here depends on the answer it is used to
    check. Inexact matches -- the ones being validated -- are ignored.
    """
    presence = {c.get("name"): set(c.get("chapters_present") or [])
                for c in characters if c.get("name")}
    if script_dir is None or not Path(script_dir).is_dir():
        return presence

    index = build_alias_index(characters)
    for path in sorted(Path(script_dir).glob("Chapter *.json")):
        label = path.stem.replace("Chapter ", "", 1)
        try:
            lines = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        for line in lines:
            norm = _normalize((line.get("speaker") or ""))
            name = index.get(norm)          # exact tier only, by construction
            if name in presence:
                presence[name].add(label)
    return presence


def match_speaker(speaker: str, index: dict, unit: str = None, presence: dict = None) -> str:
    """Resolve a raw script speaker label to a canonical character name,
    tolerating the kind of spacing/typo drift scene-chunking produces
    (see module docstring). None if nothing matches closely enough.

    Three tiers: exact normalized match, then WHOLE-TOKEN containment
    (catches a bare "PARVUS" against the alias "Brother Parvus" -- a real
    contained name but too different in length for similarity-ratio fuzzy
    matching to catch), then fuzzy match for typos of similar length (e.g.
    "TOUMEVILE" missing a letter from "TOUMEVILLE").

    The middle tier used to test raw substring containment against the
    squashed keys, which has no notion of where words begin. Measured on a
    real book, that silently misvoiced 41 lines: "THE GRANDFATHER" x27 was
    narrated as The Baron Sanguis because `father` is a tail of
    `grandfather`, "DRIDER" x6 as Jack Sanguis via `rider`, "CREATURE" x6,
    "THE DROW" x2. Matching whole tokens instead rejects all four while
    still resolving every genuine contained-name case.

    It also collects EVERY candidate rather than returning the first one it
    trips over. When several distinct characters match, the label is
    genuinely ambiguous ("ELVEN GIRL" fits three of them) and the honest
    answer is None -- that routes it to the unresolved-speakers UI for a
    human decision, instead of picking whoever happens to come first in
    characters.json. Longest key wins among candidates for the SAME
    character, so the choice is deterministic rather than dict-ordered.
    """
    norm = _normalize(speaker)
    if not norm:
        return None
    if norm in index:
        return index[norm]

    def plausible(name):
        """Reject an INEXACT match into a chapter the character never appears in.

        Exact matches above skip this: an exact name or alias is trustworthy on
        its own, and chapters_present can be incomplete.

        Every tier below infers from partial evidence, and the failure it
        produces is silent -- the label resolves, so nothing surfaces it for
        review, and the lines simply render in the wrong voice. Found live:
        "GUARD" (Jax working the door in Book 1 1) matched Adrian West through
        his alias "the guard captain", because `guard` is a whole token of it.
        Adrian West does not appear until Book 1 3. Four lines were set to
        render in his voice with nothing reporting it.

        Missing data is not evidence: a character with no chapters_present at
        all, or a call that does not say which unit it is in, is allowed
        through unchanged.
        """
        if unit is None or not presence:
            return True
        seen = presence.get(name)
        return not seen or unit in seen

    tokens = getattr(index, "tokens", None)
    if tokens:
        speaker_tokens = _tokens(speaker)
        name_keys = getattr(index, "name_keys", set())
        named, aliased = [], []
        for key, name in index.items():
            key_tokens = tokens.get(key)
            if not key_tokens or len(key) < MIN_SUBSTRING_ALIAS_LENGTH:
                continue
            floor = (MIN_LABEL_LENGTH_FOR_NAME if key in name_keys
                     else MIN_LABEL_LENGTH_FOR_ALIAS)
            if len(norm) < floor:
                continue
            if _is_subsequence(speaker_tokens, key_tokens) or _is_subsequence(key_tokens, speaker_tokens):
                (named if key in name_keys else aliased).append((len(key), key, name))

        # A match against a character's own NAME outranks everything below,
        # including the alias-collision veto. Real case: "WEST" x35 is Adrian
        # West, and `west` is also listed as an alias by a second, junk
        # character -- so the collision is in the alias data, while the name
        # match is sound. Vetoing on the collision lost all 35 lines.
        if {n for _, _, n in named} and len({n for _, _, n in named}) == 1:
            winner = max(named)[2]
            return winner if plausible(winner) else None
        if named:
            return None

        # No name matched. Now a label that IS a known-ambiguous alias, or
        # contains one as whole tokens, is unresolvable by definition -- a
        # longer alias must not launder it into a confident answer. "the
        # creature" is claimed by two characters, so a bare "CREATURE" cannot
        # resolve through one of them's "the creature of power".
        for key, key_tokens in getattr(index, "ambiguous_tokens", {}).items():
            # Veto only when the label says nothing BEYOND the ambiguous
            # alias. "CREATURE" is contained in the contested "the creature"
            # and adds nothing, so it inherits the ambiguity. "THE CREATURE
            # OF POWER" carries extra tokens that do distinguish, and is
            # allowed through to the alias tier below.
            if _is_subsequence(speaker_tokens, key_tokens):
                return None

        if len({n for _, _, n in aliased}) > 1:
            return None
        if aliased:
            winner = max(aliased)[2]
            return winner if plausible(winner) else None

    if len(norm) < FUZZY_MIN_LENGTH:
        return None
    long_keys = [k for k in index.keys() if len(k) >= FUZZY_MIN_LENGTH]
    close = get_close_matches(norm, long_keys, n=1, cutoff=FUZZY_MATCH_CUTOFF)
    if not close:
        return None
    winner = index[close[0]]
    return winner if plausible(winner) else None


def tally_speaking_lines(vault_path: Path, book_name: str, characters: list, labels: set = None) -> dict:
    """Count each character's real speaking lines across every already-
    scene-chunked <book>/script/Chapter *.json file, resolved through the
    same match_speaker/build_alias_index typo/alias-tolerant matching
    narration.py's synthesis step uses -- this is the "how much does this
    character actually speak" signal cast-tiering (main vs. supporting
    cast) is based on. "NARRATOR" lines are skipped entirely (the narrator
    is never a candidate for archetype reassignment).

    `labels`, when given, restricts the tally to those chapter labels --
    used to answer "how much does this character speak *in book 2*" for a
    multi-volume project, without changing the whole-book default.

    Alongside the line count it returns two measures a line count cannot
    express, both used by cast-tiering's composite rule:

      `chars`    -- total spoken characters. A line is a terrible unit of
                    "how much will I actually hear this person": measured on
                    this book, Hephaestus and The Paladin have the SAME 38
                    lines, but Hephaestus speaks 7,639 characters to The
                    Paladin's 3,792. Lydia is 6th by lines and 14th by
                    volume (138 lines averaging 61 chars).
      `chapters` -- how many distinct chapters they speak in. This is what
                    separates a recurring character from the NPC who haggles
                    for two pages and is never heard again: The Paladin's 38
                    lines are all in ONE chapter, Hephaestus' are spread
                    over nine.

    Returns {"counts": {name: line_count}, "chars": {name: char_count},
             "chapters": {name: distinct_chapter_count},
             "unmatched": {raw_speaker: line_count}}.
    """
    index = build_alias_index(characters)
    script_dir = vault.book_dir(vault_path, book_name) / "script"
    presence = build_presence(characters, script_dir)
    counts, chars, chapters, unmatched = {}, {}, {}, {}
    for script_path in sorted(script_dir.glob("Chapter *.json")):
        label = script_path.stem[len("Chapter "):]
        if labels is not None and label not in labels:
            continue
        try:
            lines = json.loads(script_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        for line in lines:
            raw = line.get("speaker")
            if not raw or raw == "NARRATOR":
                continue
            canonical = match_speaker(raw, index, label, presence)
            if canonical is None:
                unmatched[raw] = unmatched.get(raw, 0) + 1
            else:
                counts[canonical] = counts.get(canonical, 0) + 1
                chars[canonical] = chars.get(canonical, 0) + len(line.get("text") or "")
                chapters.setdefault(canonical, set()).add(label)
    return {"counts": counts, "chars": chars,
            "chapters": {name: len(labels_seen) for name, labels_seen in chapters.items()},
            "unmatched": unmatched}


MAX_SAMPLE_LINES = 5


def collect_unmatched_speaker_samples(vault_path: Path, book_name: str, characters: list,
                                      labels=None) -> dict:
    """Like tally_speaking_lines, but for building a stub profile for each
    unmatched speaker instead of just counting: a few real dialogue lines
    (for demographic inference) and which chapters they appear in (for
    chapters_present). Pronoun/generic-title labels (GENERIC_ALIASES) are
    excluded entirely -- e.g. a bare "I" is a floating first-person
    reference, not a distinct speaker, and giving it its own fixed voice
    would misattribute every real character's first-person line it's
    standing in for, which is strictly worse than the current silent drop.

    `labels` restricts the scan to the units that currently exist, exactly as
    in tally_speaking_lines. Unit labels are recomputed from the chapter list
    on every request, never stored, so a change to the labelling scheme
    renames every unit while the scripts on disk keep their old filenames --
    and a bare glob cannot tell a stranded script from a live one. Found
    live: renaming the volume prefix "B1 " -> "Book 1 " left 28 orphaned
    scripts beside the run that replaced them, and this function counted
    both, reporting roughly double the real speaker tallies. Same failure as
    read_character_notes' stale Chapter folders; same fix.

    Returns {raw_speaker: {"lines": [str, ...], "chapters": [str, ...], "line_count": int}}.
    """
    index = build_alias_index(characters)
    presence = build_presence(characters, vault.book_dir(vault_path, book_name) / "script")
    orphans = {}
    script_dir = vault.book_dir(vault_path, book_name) / "script"
    for script_path in sorted(script_dir.glob("Chapter *.json")):
        label = script_path.stem.removeprefix("Chapter ").strip()
        if labels is not None and label not in labels:
            continue
        try:
            lines = json.loads(script_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        for line in lines:
            raw = line.get("speaker")
            if not raw or raw == "NARRATOR" or raw.lower().strip() in GENERIC_ALIASES:
                continue
            if match_speaker(raw, index, label, presence) is not None:
                continue
            entry = orphans.setdefault(raw, {"lines": [], "chapters": [], "line_count": 0})
            entry["line_count"] += 1
            if label not in entry["chapters"]:
                entry["chapters"].append(label)
            if len(entry["lines"]) < MAX_SAMPLE_LINES and line.get("text"):
                entry["lines"].append(line["text"])
    return orphans
