"""Work out how a given book separates its paragraphs.

Two parts of the pipeline need to know where a paragraph ends, and until now
each one assumed an answer instead of asking:

* `character_modeling._split_oversized_chapter` split spans on "\\n\\n" to find
  cut points for oversized chapters;
* `pacing.annotate_paragraph_breaks` treated *any* newline as a paragraph
  boundary when deciding pause length.

Those two assumptions contradict each other, and on the book this project was
built against the first one is simply wrong. Measured over its 385,730 words:

    split on "\\n\\n"      91 blocks    mean 4,238.8 words per block
    split on "\\n"     12,228 blocks    mean    31.5 words per block

A 4,000-word paragraph does not exist. In that book "\\n\\n" marks *chapter*
boundaries, so the splitter was being handed the chapter's own edges as its
only candidate cut points -- median 2 per chapter, both terminal -- and
returned one enormous piece plus a scrap (see issue #10).

The rule here is deliberately not "count the newlines." A book that separates
paragraphs with a blank line AND hard-wraps its lines has more single newlines
than blank ones while still being a blank-line book, and splitting it on "\\n"
would treat every wrapped line as a paragraph. Instead: **prefer blank lines,
and reject that answer only when it produces blocks too large to be
paragraphs.** Prose paragraphs run tens of words; the failure case here ran
thousands, so the two are separated by more than two orders of magnitude and
the threshold does not need to be precise.

Checked against the other book on hand (Good Omens, 107,964 words), which is a
conventional blank-line book: 4,091 blocks either way, 26.4 words each -- both
conventions agree, and `separator()` returns "\\n\\n" as it should.
"""

BLANK_LINE = "\n\n"
SINGLE_LINE = "\n"

# A paragraph longer than this is taken as evidence that "\n\n" is separating
# something bigger than paragraphs. Prose paragraphs are tens of words; the
# real failure case measured 4,238. Anywhere in the hundreds works.
MAX_PLAUSIBLE_PARAGRAPH_WORDS = 250

# Below this many blocks there is not enough evidence to judge a mean, and a
# short span (one chapter, an excerpt) can legitimately hold few paragraphs.
# Such a text is left on the conventional answer rather than guessed at.
MIN_BLOCKS_TO_JUDGE = 8


def blocks(text: str, sep: str) -> list:
    """Non-empty, stripped blocks of `text` under separator `sep`."""
    return [b for b in text.split(sep) if b.strip()]


def mean_words(text: str, sep: str) -> float:
    """Mean words per block, or 0.0 when there are no blocks at all."""
    found = blocks(text, sep)
    if not found:
        return 0.0
    return len(text.split()) / len(found)


def separator(text: str) -> str:
    """Which string separates paragraphs in this book: "\\n\\n" or "\\n".

    Returns BLANK_LINE unless blank-line blocks come out implausibly large,
    which is the signal that "\\n\\n" is marking sections rather than
    paragraphs. See the module docstring for the measurements.
    """
    if not text:
        return BLANK_LINE
    found = blocks(text, BLANK_LINE)
    if len(found) < MIN_BLOCKS_TO_JUDGE:
        # Either the text has no blank lines at all, or too few to judge. If
        # single newlines would do materially better, take them; otherwise
        # stay on the conventional answer.
        if len(blocks(text, SINGLE_LINE)) > len(found):
            return SINGLE_LINE
        return BLANK_LINE
    if mean_words(text, BLANK_LINE) > MAX_PLAUSIBLE_PARAGRAPH_WORDS:
        return SINGLE_LINE
    return BLANK_LINE


def describe(text: str) -> dict:
    """Both candidate readings plus the verdict -- for reporting to a human
    who is deciding whether to trust it, and for the tests."""
    return {
        "separator": separator(text),
        "blank_line_blocks": len(blocks(text, BLANK_LINE)),
        "blank_line_mean_words": round(mean_words(text, BLANK_LINE), 1),
        "single_line_blocks": len(blocks(text, SINGLE_LINE)),
        "single_line_mean_words": round(mean_words(text, SINGLE_LINE), 1),
    }
