import re

MIN_HELPER_WORDS = 15
MAX_HELPER_WORDS = 300
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+")


def _context_word_count(block_word_count: int, helper_length: int) -> int:
    if helper_length <= 0:
        return 0
    return max(MIN_HELPER_WORDS, min(MAX_HELPER_WORDS, block_word_count // helper_length))


def context_before(text: str, offset: int, block_word_count: int, helper_length: int) -> str:
    """Sentence-aligned text immediately before `offset` in `text`.

    Meant for artificial splits in the prose (see chapters.detect_fixed_size_chapters)
    so downstream LLM processing gets a bit of runway into what just happened,
    instead of being confused by a harsh, non-narrative cut. Also reusable for
    stage 4 scene chunking's rolling-tail context -- same shape of problem,
    a chunk boundary that isn't a real discontinuity.

    Context size scales with the block it belongs to: `block_word_count //
    helper_length`, bounded to [MIN_HELPER_WORDS, MAX_HELPER_WORDS] -- a large
    block (e.g. a fixed-size fallback chapter) pulls proportionally more
    surrounding context than a small one (e.g. a dialogue chunk), never less
    than about a sentence's worth or more than a couple of paragraphs.
    Snapped to whole sentences, never cut mid-sentence.
    """
    target = _context_word_count(block_word_count, helper_length)
    if target == 0 or offset <= 0:
        return ""
    sentences = _SENTENCE_SPLIT.split(text[:offset].strip())
    collected = []
    words = 0
    for sentence in reversed(sentences):
        if not sentence:
            continue
        collected.insert(0, sentence)
        words += len(sentence.split())
        if words >= target:
            break
    return " ".join(collected).strip()


def context_after(text: str, offset: int, block_word_count: int, helper_length: int) -> str:
    """Sentence-aligned text immediately after `offset` in `text`. See context_before."""
    target = _context_word_count(block_word_count, helper_length)
    if target == 0 or offset >= len(text):
        return ""
    sentences = _SENTENCE_SPLIT.split(text[offset:].strip())
    collected = []
    words = 0
    for sentence in sentences:
        if not sentence:
            continue
        collected.append(sentence)
        words += len(sentence.split())
        if words >= target:
            break
    return " ".join(collected).strip()
