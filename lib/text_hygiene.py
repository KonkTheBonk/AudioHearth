"""Find the things in a converted book that a TTS model will read out loud
and a listener will hate.

This is the scan that runs at import, alongside the watermark check that
`watermark.py` has always done for PDFs but that only main.py's CLI ever
called. The two answer different questions:

  watermark.py  -- "is the same block of text repeating on every page?"
                   Structural, needs page boundaries, PDF-shaped.
  this module   -- "is there anything IN the text that shouldn't be spoken?"
                   Pattern-based, works on the final text, so it covers
                   every format including epub and txt.

Every rule here earned its place by being something the pipeline reads
aloud. A URL becomes "h t t p colon slash slash"; a stray `<i>` becomes
"less than i greater than"; a PDF page number stranded on its own line
becomes the narrator saying "two hundred and fourteen" mid-sentence; a
soft-hyphenated line break turns one word into two half-words.

Nothing here edits anything on its own. `scan()` reports, `apply()` acts,
and the caller decides which is which -- because "remove every URL" is
correct for a scanned PDF's footer and wrong for a book about the internet
that quotes one in dialogue. Recommended-by-default is a suggestion the UI
shows pre-ticked, not a decision this module makes.
"""
import html
import re
import unicodedata

# Nothing structural distinguishes a URL a PDF converter left in a footer
# from one the author wrote into a character's line, so the samples matter:
# they are what the user looks at to decide, and they are why every rule
# reports its matches rather than just a count.
SAMPLE_LIMIT = 8

_TLDS = r"com|net|org|io|co\.uk|edu|gov|info|me|dev|app"

RULES = [
    # Email before URL, and the URL rule refuses to start after an "@" or a
    # word character. Both halves of that matter: "a@b.com" contains a
    # perfectly good bare domain, so a URL-first pass eats "b.com" and leaves
    # the reader with "a@" -- found exactly that way on a test corpus. The
    # ordering here is the ordering apply() uses, deliberately (see apply()).
    {
        "id": "email",
        "label": "Email addresses",
        "why": "Same problem as a URL, plus the @ becomes \"at sign\".",
        "recommended": True,
        "scope": "span",
        "pattern": re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),
    },
    {
        "id": "url",
        "label": "Web addresses",
        "why": "Read aloud character by character -- \"h t t p colon slash slash\".",
        "recommended": True,
        "scope": "span",
        "pattern": re.compile(
            r"https?://\S+"
            r"|(?<![@\w.])www\.[^\s<>\"]+"
            r"|(?<![@\w.])\b[\w-]+\.(?:" + _TLDS + r")\b(?:/\S*)?",
            re.IGNORECASE,
        ),
    },
    {
        "id": "html_tag",
        "label": "Leftover HTML/XML tags",
        "why": "Conversion residue. Spoken as \"less than i greater than\".",
        "recommended": True,
        "scope": "span",
        "pattern": re.compile(r"</?[a-zA-Z][a-zA-Z0-9]*(?:\s[^<>]{0,200})?/?>"),
    },
    {
        "id": "html_entity",
        "label": "HTML entities",
        "why": "&amp;amp; and &amp;#8217; are spoken literally. Decoded rather than deleted -- "
               "the character they stand for is real text.",
        "recommended": True,
        "scope": "span",
        "fix": "unescape",
        "pattern": re.compile(r"&(?:[a-zA-Z][a-zA-Z0-9]{1,10}|#\d{1,6}|#x[0-9a-fA-F]{1,5});"),
    },
    {
        "id": "page_number_line",
        "label": "Stranded page numbers",
        "why": "A PDF page number on its own line lands mid-sentence in the audio. "
               "Only flagged when the numbers actually ascend through the book -- see "
               "_ascending_enough().",
        "recommended": True,
        "scope": "line",
        "gate": "ascending",
        "pattern": re.compile(r"^\s*(?:page\s+)?\d{1,4}\s*$", re.IGNORECASE),
    },
    {
        "id": "hyphen_linebreak",
        "label": "Words split across a line break",
        "why": "\"some-\\nthing\" is two half-words to the TTS model. Rejoined, not deleted.",
        "recommended": True,
        "scope": "span",
        "fix": "join_hyphen",
        # Requires lowercase on both sides: an uppercase second half is far
        # more likely a real compound at a line end ("Anglo-\nSaxon") than a
        # hyphenation artifact, and rejoining that one is also harmless --
        # but requiring lowercase keeps the false-positive count honest in
        # the report, which is what the user is deciding from.
        "pattern": re.compile(r"([a-z])-\n([a-z])"),
    },
    {
        "id": "control_char",
        "label": "Invisible/control characters",
        "why": "Zero-width spaces, soft hyphens and private-use glyphs from a bad font map. "
               "Invisible on screen, unpredictable in the model's tokenizer.",
        "recommended": True,
        "scope": "span",
        # Written as escapes rather than literals on purpose: these are
        # exactly the characters that get silently mangled by any tool that
        # touches this file, which would quietly turn the rule into a no-op.
        "pattern": re.compile(
            "[\\x00-\\x08\\x0b\\x0c\\x0e-\\x1f\\x7f"          # C0 controls
            "\\u00ad"                                      # soft hyphen
            "\\u200b-\\u200f\\u202a-\\u202e\\u2060\\ufeff"      # zero-width + bidi marks
            "\\ufffd"                                      # replacement char (failed decode)
            "\\ue000-\\uf8ff]"                             # private use area
        ),
    },
    {
        "id": "nbsp",
        "label": "Non-breaking spaces",
        "why": "Layout residue -- epub tables arrive full of them. Replaced with an ordinary "
               "space rather than deleted, so words don't run together.",
        "recommended": True,
        "scope": "span",
        "fix": "space",
        "pattern": re.compile("[\\u00a0\\u2007\\u202f]"),
    },
    {
        "id": "front_matter",
        "label": "Contents list and copyright page",
        "why": "A table of contents read aloud is a minute of chapter names with no pauses, and the "
               "copyright block is boilerplate. Some listeners want the front matter kept, so this is "
               "a toggle rather than a default.",
        "recommended": True,
        "scope": "line",
        "gate": "front_matter",
        # Two signals, both matched line by line and then gated together.
        # Deliberately NOT "a run of consecutive short lines": this book's
        # LitRPG stat blocks are exactly that ("Rarity", "Magical", "1) Cure
        # Disease"), and a length-only rule would eat them. A contents entry
        # is chapter-heading-SHAPED, which a stat block never is.
        "pattern": re.compile(
            r"^\s*("
            r"contents|table of contents|dedication|prologue|epilogue|foreword|afterword|"
            r"acknowledge?ments?|about the author|also by\b.*|"
            r"(chapter|part|book|section|volume)\s+[\dIVXLCivxlc]+\b.*|"
            r"(chapter|part|book|section|volume)\s+(one|two|three|four|five|six|seven|eight|nine|ten|"
            r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|"
            r"thirty|forty|fifty)([-\s]\w+)?\b.*|"
            r".{0,80}(all rights reserved|this is a work of fiction|no part of this publication|"
            r"no part of this book|isbn[\s:-]|copyright\s|\u00a9\s|cover by|typography by|"
            r"cover art by|edited by).{0,80}"
            r")\s*$",
            re.IGNORECASE),
    },
    {
        "id": "separator_run",
        "label": "Scene-break rules (***, ___, ---)",
        "why": "Usually harmless, occasionally spoken as \"asterisk asterisk asterisk\". "
               "NOT recommended by default -- these often mark a real scene break, and "
               "removing them removes the pause cue with it.",
        "recommended": False,
        "scope": "line",
        "pattern": re.compile(r"^\s*[*_~=#-]{3,}\s*$"),
    },
]

RULES_BY_ID = {rule["id"]: rule for rule in RULES}

# A page number ascends through the book; a number that happens to sit on its
# own line does not. Both look identical line-by-line, which is why the naive
# rule is dangerous: measured on the live Brightblade epub it matched 159
# lines, and every one sampled was a LitRPG stat value ("Agility" / "8" /
# "Governs dodge and movement"). Stripping those would have silently deleted
# every number from every character sheet in the book, and the rule is
# recommended-by-default, so it would have arrived pre-ticked.
MIN_PAGE_NUMBER_CANDIDATES = 5
MIN_ASCENDING_FRACTION = 0.75
MAX_PAGE_NUMBER_STEP = 3


def _ascending_enough(values: list) -> bool:
    """Do these numbers look like page numbering rather than coincidence?

    Real page numbers step forward by 1 (or by a small number, when only
    some pages carry a number in the text layer). Judged on the fraction of
    consecutive pairs that step forward at all, so a handful of missing or
    duplicated page numbers doesn't disqualify a genuine sequence.
    """
    if len(values) < MIN_PAGE_NUMBER_CANDIDATES:
        return False
    steps = [b - a for a, b in zip(values, values[1:])]
    forward = sum(1 for s in steps if 0 < s <= MAX_PAGE_NUMBER_STEP)
    return forward / len(steps) >= MIN_ASCENDING_FRACTION


# A contents list is a run, not a scattering: one line reading "Chapter One"
# in the middle of a story is the story. Requiring several in close proximity
# is what separates a table of contents from a chapter heading doing its job.
MIN_FRONT_MATTER_RUN = 4
FRONT_MATTER_GAP = 3          # non-matching lines tolerated inside one run


def _front_matter_runs(hits: list) -> list:
    """Keep only hits that belong to a run of at least MIN_FRONT_MATTER_RUN,
    allowing a few interleaved lines (a title page sits between the title and
    the contents list)."""
    if not hits:
        return []
    keep, run = [], [hits[0]]
    for index in hits[1:]:
        if index - run[-1] <= FRONT_MATTER_GAP + 1:
            run.append(index)
        else:
            if len(run) >= MIN_FRONT_MATTER_RUN:
                keep.extend(run)
            run = [index]
    if len(run) >= MIN_FRONT_MATTER_RUN:
        keep.extend(run)
    return keep


def _line_hits(rule: dict, lines: list) -> list:
    """Indices of the lines a line-scoped rule matches, after any gate.

    Both scan() and apply() go through this, so what gets reported is by
    construction exactly what gets removed -- a gate that only existed on
    one side would be a way to delete something the user was never shown.
    """
    hits = [i for i, line in enumerate(lines) if rule["pattern"].match(line)]
    if rule.get("gate") == "front_matter":
        return _front_matter_runs(hits)
    if rule.get("gate") == "ascending":
        values = []
        for i in hits:
            digits = re.search(r"\d+", lines[i])
            values.append(int(digits.group(0)))
        if not _ascending_enough(values):
            return []
    return hits


def _line_index(text: str) -> list:
    """Start offset of every line, for turning a match offset into a line
    number without scanning the whole string per match."""
    starts = [0]
    for match in re.finditer(r"\n", text):
        starts.append(match.end())
    return starts


def _line_of(starts: list, offset: int) -> int:
    lo, hi = 0, len(starts) - 1
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if starts[mid] <= offset:
            lo = mid
        else:
            hi = mid - 1
    return lo + 1


def _sample(text: str, start: int, end: int, radius: int = 40) -> str:
    """The match plus enough surrounding words to judge it by."""
    left = max(0, start - radius)
    right = min(len(text), end + radius)
    prefix = "..." if left > 0 else ""
    suffix = "..." if right < len(text) else ""
    return (prefix + text[left:right] + suffix).replace("\n", "⏎")


def scan(text: str, rule_ids: list = None) -> list:
    """Report every rule that matched, most-hits first.

    Report-only by construction: no argument to this function can change
    `text`, so a scan is always safe to run on a book that is already deep
    into the pipeline.
    """
    findings = []
    starts = _line_index(text)
    lines = text.split("\n")
    for rule in RULES:
        if rule_ids is not None and rule["id"] not in rule_ids:
            continue
        samples, count = [], 0
        if rule["scope"] == "line":
            hits = _line_hits(rule, lines)
            count = len(hits)
            for i in hits[:SAMPLE_LIMIT]:
                samples.append({"line": i + 1, "text": lines[i].strip()[:120]})
        else:
            for match in rule["pattern"].finditer(text):
                count += 1
                if len(samples) < SAMPLE_LIMIT:
                    samples.append({
                        "line": _line_of(starts, match.start()),
                        "text": _sample(text, match.start(), match.end()),
                    })
        if count:
            findings.append({
                "rule": rule["id"],
                "label": rule["label"],
                "why": rule["why"],
                "recommended": rule["recommended"],
                "count": count,
                "samples": samples,
            })
    findings.sort(key=lambda f: -f["count"])
    return findings


def _collapse(text: str) -> str:
    """Tidy what a deletion left behind: doubled spaces mid-line, and a line
    that deletion emptied entirely. Deliberately does not touch paragraph
    breaks -- those carry pacing information into the chunker."""
    text = re.sub(r"[ \t]{2,}", " ", text)
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def apply(text: str, rule_ids: list) -> tuple:
    """Apply the named rules. Returns (new_text, {rule_id: removals}).

    Order is fixed rather than following the caller's list: the hyphen
    rejoin has to happen before anything that rewrites line structure, and
    entity decoding has to happen after tag removal (so a `&lt;i&gt;` that
    decodes into a tag is caught as a tag, not left as one).
    """
    applied = {}
    ordered = [r for r in RULES if r["id"] in set(rule_ids or [])]
    for rule in ordered:
        fix = rule.get("fix")
        if rule["scope"] == "line":
            lines = text.split("\n")
            drop = set(_line_hits(rule, lines))
            applied[rule["id"]] = len(drop)
            text = "\n".join(l for i, l in enumerate(lines) if i not in drop)
        elif fix == "space":
            text, n = rule["pattern"].subn(" ", text)
            applied[rule["id"]] = n
        elif fix == "join_hyphen":
            text, n = rule["pattern"].subn(r"\1\2", text)
            applied[rule["id"]] = n
        elif fix == "unescape":
            n = 0

            def _decode(match):
                nonlocal n
                n += 1
                decoded = html.unescape(match.group(0))
                # An entity that decodes to a control/invisible character is
                # the problem this rule exists to remove, not a repair worth
                # keeping -- &#8203; is a zero-width space spelled out.
                if len(decoded) == 1 and unicodedata.category(decoded) in ("Cc", "Cf"):
                    return ""
                return decoded

            text = rule["pattern"].sub(_decode, text)
            applied[rule["id"]] = n
        else:
            text, n = rule["pattern"].subn("", text)
            applied[rule["id"]] = n
    return _collapse(text), applied


# -- watermark, bridged in from watermark.py ---------------------------------
# watermark.detect_repeating_blocks() needs PAGES, which only exist during
# conversion, so the detection result is carried forward as a list of lines
# and re-expressed here as "drop any line equal to one of these". That makes
# it removable from the finished text like every other rule, instead of
# needing the source document re-converted -- and it stays honest, because
# the count reported is the count of lines that will actually go.

WATERMARK_RULE_ID = "watermark"


def watermark_hits(text: str, lines: list) -> list:
    """Indices of text lines matching a detected watermark block line."""
    if not lines:
        return []
    targets = {l.strip() for l in lines if l.strip()}
    return [i for i, line in enumerate(text.split("\n")) if line.strip() in targets]


def watermark_finding(text: str, lines: list) -> dict:
    hits = watermark_hits(text, lines)
    if not hits:
        return None
    stripped = [l.strip() for l in lines if l.strip()]
    return {
        "rule": WATERMARK_RULE_ID,
        "label": "Repeating page header/footer",
        "why": "The same block repeats on most pages of the source PDF -- a watermark from the "
               "tool that produced it, not part of the book. Read aloud once per page.",
        "recommended": True,
        "count": len(hits),
        "samples": [{"line": i + 1, "text": text.split("\n")[i].strip()[:120]} for i in hits[:SAMPLE_LIMIT]],
        "block": stripped,
    }


def apply_watermark(text: str, lines: list) -> tuple:
    drop = set(watermark_hits(text, lines))
    if not drop:
        return text, 0
    kept = [l for i, l in enumerate(text.split("\n")) if i not in drop]
    return _collapse("\n".join(kept)), len(drop)


def summarize(findings: list) -> str:
    """One line for a console/log, e.g. "142 web addresses, 27 stranded page numbers"."""
    if not findings:
        return "nothing flagged"
    return ", ".join(f"{f['count']} x {f['label'].lower()}" for f in findings)
