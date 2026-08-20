from collections import Counter

MIN_PAGE_FRACTION = 0.3
MIN_LINE_MAJORITY = 0.5
MAX_BLOCK_LENGTH = 200


def _dominant_run(page_lines: list, from_end: bool) -> list:
    block = []
    for i in range(MAX_BLOCK_LENGTH):
        if from_end:
            candidates = [lines[-(i + 1)] for lines in page_lines if len(lines) > i]
        else:
            candidates = [lines[i] for lines in page_lines if len(lines) > i]
        if len(candidates) < len(page_lines) * MIN_PAGE_FRACTION:
            break
        line, count = Counter(candidates).most_common(1)[0]
        if count / len(candidates) < MIN_LINE_MAJORITY:
            break
        if from_end:
            block.insert(0, line)
        else:
            block.append(line)
    return block


def detect_repeating_blocks(pages: list) -> tuple:
    """Find blocks of lines that repeat at the start and/or end of most pages.

    Built for the case where a PDF's text layer has a watermark (e.g. from a
    cracked/trial OCR tool) injected into every page -- often both a header
    and a footer block -- diluted enough by real prose that per-page
    word-count checks can't catch it (see formater.is_valid_text). Walks
    line-position by line-position from each end, extending the block for as
    long as some single line value dominates that position across enough
    pages; stops once pages diverge into their own (real) content.

    Returns (leading_block, trailing_block); either may be empty.
    """
    page_lines = [[l.strip() for l in p.split("\n") if l.strip()] for p in pages]
    if not page_lines:
        return [], []
    return _dominant_run(page_lines, from_end=False), _dominant_run(page_lines, from_end=True)


def strip_blocks(pages: list, leading: list, trailing: list) -> list:
    """Remove `leading`/`trailing` lines from the start/end of each page that has them."""
    if not leading and not trailing:
        return pages
    cleaned = []
    for page in pages:
        lines = [l.strip() for l in page.split("\n") if l.strip()]
        if leading and lines[: len(leading)] == leading:
            lines = lines[len(leading):]
        if trailing and lines[len(lines) - len(trailing):] == trailing:
            lines = lines[: len(lines) - len(trailing)]
        cleaned.append("\n".join(lines))
    return cleaned
