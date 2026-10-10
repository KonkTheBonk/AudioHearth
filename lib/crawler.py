"""Ingest a book from its web address, and keep it current as the author writes.

A file ingest has to *find* its chapters: `chapters.detect_headings` runs
regexes over the whole text, and it is wrong often enough that there is an LLM
verification pass sitting behind it. A crawl does not have that problem. The
source site already knows where every chapter starts and lightnovel-crawler
hands that over intact, so this path skips detection entirely and writes an
authoritative chapter list.

The tool is driven as a subprocess rather than imported: it is a separate
application with its own dependency tree, its own database under ~/.lncrawl,
and a CLI that is the documented interface. Four things about it were measured
against Royal Road on 2026-09-08 rather than assumed, and each one decides
something here:

  `--resume -f json` exports nothing. With no new chapter it prints "All
  selected chapters are already downloaded" and exits 0 *before* the export
  step, so a caller that asked for an artifact gets none at all. `--all -f
  json` always exports and still skips whatever is already in the store --
  re-exporting 40 cached chapters took one second and no network. So there is
  ONE command here, used for the first ingest and for every later update, and
  "check for updates" is not a separate code path.

  Every chapter body repeats its own heading. Chapter 1 opens with a paragraph
  reading "Chapter 001 / Homecoming" while its metadata title is "1.
  Homecoming" -- the same text twice, in 40 of 40 chapters. Concatenated
  naively the narrator announces every chapter twice, which is the bug that
  produced an 11-second duplicated "Chapter I" marker on an earlier book.
  `_strip_repeated_heading` removes it, conservatively (see there).

  `serial` is not the author's chapter number. Interludes take slots: serial 18
  is "Interlude 1 - Crystal Mountain" and serial 19 is "18. Incursion".
  Emitting "Chapter 19" for the latter would be wrong, so the heading is built
  from the title, which carries the author's own numbering, and `serial` is
  used only for ordering.

  The pasted URL is not the canonical one. A Royal Road link copied from the
  page carries a `?review=` query and often a truncated slug
  ("zenith-of-s"), which the site resolves by id. So artifacts are matched on
  host + numeric id, never on the URL string, and the canonical URL is read
  back out of the artifact for storage.

`diff()` is what makes an ongoing serial cheap: it compares by the site's own
per-chapter permalink, so appending is only ever appending. Existing offsets
never move, and Phase A and chunking hash a unit's text CONTENT rather than its
position, so everything already rendered stays valid.
"""
import hashlib
import json
import os
import re
import select
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from bs4 import BeautifulSoup, Comment, NavigableString

import character_modeling
import vault

BINARY_NAMES = ("lncrawl", "lightnovel-crawler")
FALLBACK_BIN_DIR = Path.home() / ".local" / "bin"

DATA_DIR = Path.home() / ".lncrawl"
NOVELS_DIR = DATA_DIR / "novels"
ARTIFACT_GLOB = "*/artifacts/*.json.zip"
ARTIFACT_FORMAT = "json"

# A first crawl of a long serial is genuinely slow (hundreds of chapters, rate
# limited by the source). This is a stall guard, not a budget.
DEFAULT_TIMEOUT = 3 * 60 * 60

# Longest heading paragraph measured on the reference book is 44 characters.
# The cap is what stops a real opening paragraph from ever being considered.
HEADING_MAX_CHARS = 200

SEPARATOR = "\n\n"

# Kept for the error message when the tool exits non-zero: its own traceback is
# far more useful than anything this module could say about it.
TAIL_LINES = 25

# Optional leading "<word> <number>" on either a metadata title or the heading
# paragraph inside the body. Both are stripped before they are compared, which
# is what lets "Chapter 001 Homecoming" match "1. Homecoming".
_TITLE_LEAD = re.compile(
    r"^\s*(?:(chapter|interlude|part|episode|book|volume|act)\s*)?0*(\d+)\s*[:.)\-–—]*\s*",
    re.I,
)

# Only the document head is needed, and a novel page is large.
CANONICAL_BYTES = 200_000
CANONICAL_TIMEOUT = 15.0
# A plain urllib user-agent gets served differently by some sources.
BROWSER_UA = "Mozilla/5.0 (X11; Linux x86_64)"

_CANONICAL = (
    re.compile(rb'<link[^>]+rel=["\']canonical["\'][^>]+href=["\']([^"\']+)["\']', re.I),
    re.compile(rb'<link[^>]+href=["\']([^"\']+)["\'][^>]+rel=["\']canonical["\']', re.I),
)

_PROGRESS = re.compile(r"^([A-Za-z][A-Za-z ]*):\s+\d+%\|[^|]*\|\s*(\d+)/(\d+)")

# rich draws the tool's banner in box characters; they carry no information and
# make the job console unreadable.
_BOX = "─│╭╮╰╯├┤┬┴┼━┃"


class CrawlError(RuntimeError):
    """The crawler could not be run, or produced nothing usable."""


class CrawlCancelled(RuntimeError):
    """Cancelled at the caller's request."""


def _report(progress_callback, message, **extra):
    print(f"  {message}")
    if progress_callback:
        progress_callback({"message": message, **extra})


def binary() -> str | None:
    """The lncrawl executable, or None if it isn't installed.

    Checks PATH first, then ~/.local/bin explicitly: a `pip install --user`
    lands there, and the server does not necessarily inherit a login shell's
    PATH.
    """
    for name in BINARY_NAMES:
        found = shutil.which(name)
        if found:
            return found
    for name in BINARY_NAMES:
        candidate = FALLBACK_BIN_DIR / name
        if candidate.is_file():
            return str(candidate)
    return None


def available() -> bool:
    return binary() is not None


def normalize_url(url: str) -> str:
    """The address with tracking query and fragment removed.

    A link copied off a Royal Road page carries `?review=<id>`, which is not
    part of the novel's identity and would be stored and re-crawled forever.
    The scheme check is the only validation that matters here: the address is
    passed to a subprocess as a list element, never through a shell, so the
    risk is not injection but handing the crawler a `file://` or `data:` URL.
    """
    parts = urlsplit((url or "").strip())
    if parts.scheme.lower() not in ("http", "https"):
        raise CrawlError(f"Not a web address: {url!r}. Paste the novel's page link (http or https).")
    if not parts.netloc:
        raise CrawlError(f"That address has no site in it: {url!r}")
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path.rstrip("/"), "", ""))


def canonical_url(url: str, timeout: float = CANONICAL_TIMEOUT) -> str:
    """The site's own preferred address for this page.

    lightnovel-crawler keys its store by the URL STRING it is handed, so a
    truncated slug -- which Royal Road serves happily, and which is what a link
    copied off the page often contains -- creates a second novel in its
    database and re-downloads every chapter. Measured: crawling
    ".../71045/zenith-of-s" produced a duplicate 40-chapter entry beside the
    existing ".../71045/zenith-of-sorcery".

    A redirect is no help (the truncated form 404s on HEAD while a GET returns
    200), so this reads the page's <link rel="canonical">. Best effort by
    design: any failure returns the address unchanged, because a
    working-but-unlovely URL beats refusing to crawl.
    """
    try:
        request = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA})
        with urllib.request.urlopen(request, timeout=timeout) as response:
            head = response.read(CANONICAL_BYTES)
            final = response.url or url
    except (urllib.error.URLError, OSError, ValueError):
        return url
    for pattern in _CANONICAL:
        found = pattern.search(head)
        if found:
            resolved = found.group(1).decode("utf-8", "replace").strip()
            # Only trust it if it still points at the same novel -- a site that
            # canonicalises to its own front page must not silently redirect
            # the crawl somewhere else.
            if resolved and _novel_key(resolved) == _novel_key(url):
                return normalize_url(resolved)
    return normalize_url(final) if _novel_key(final) == _novel_key(url) else url


def _novel_key(url: str) -> tuple:
    """Host plus the numeric segments of the path.

    The identity of a Royal Road novel is its fiction id, not its slug -- a
    pasted link is routinely truncated ("zenith-of-s") and the site redirects
    it. Comparing whole URL strings would fail to recognise the artifact the
    crawl just produced. Sources with no numeric id fall back to the path.
    """
    parts = urlsplit(url or "")
    host = parts.netloc.lower()
    host = host[4:] if host.startswith("www.") else host
    numbers = tuple(s for s in parts.path.split("/") if s.isdigit())
    return (host, numbers or (parts.path.rstrip("/").lower(),))


def _artifact_state() -> dict:
    state = {}
    for path in NOVELS_DIR.glob(ARTIFACT_GLOB):
        try:
            state[path] = path.stat().st_mtime_ns
        except OSError:
            continue
    return state


def _peek_url(path: Path) -> str:
    try:
        with zipfile.ZipFile(path) as archive:
            return (json.loads(archive.read("meta.json")) or {}).get("url") or ""
    except (OSError, KeyError, ValueError, zipfile.BadZipFile):
        return ""


def _pick_artifact(before: dict, url: str) -> Path:
    """The artifact this run produced.

    Two signals, and both are needed. Freshness alone would pick up a crawl of
    a different book running at the same time; the novel key alone would find a
    stale artifact from an earlier run if this one silently wrote nothing. So:
    prefer an artifact that changed AND names this novel, and fall back to any
    artifact naming this novel so a re-export that touched nothing still
    resolves.
    """
    key = _novel_key(url)
    after = _artifact_state()
    matching = [p for p in after if _novel_key(_peek_url(p)) == key]
    if not matching:
        raise CrawlError(
            "The crawler produced no JSON artifact for this novel. "
            "Check that the address is a novel's main page, not a single chapter."
        )
    changed = [p for p in matching if before.get(p) != after[p]]
    pool = changed or matching
    return max(pool, key=lambda p: after[p])


def _clean(line: bytes) -> str:
    text = line.decode("utf-8", "replace").strip()
    if not text or all(ch in _BOX + " " for ch in text):
        return ""
    return text.strip(_BOX).strip()


def crawl(url: str, progress_callback=None, cancelled=None, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Fetch (or refresh) the novel and return {"artifact", "url", "log"}.

    Always `--all`: see the module docstring. `--noin` is the tool's headless
    switch -- without it, it asks which chapters to take at a prompt nobody is
    there to answer.
    """
    executable = binary()
    if executable is None:
        raise CrawlError(
            "lightnovel-crawler isn't installed. Install it with "
            "`pip install --user lightnovel-crawler` and try again."
        )
    url = canonical_url(normalize_url(url))
    before = _artifact_state()
    args = [executable, "crawl", url, "--noin", "--all", "-f", ARTIFACT_FORMAT]

    _report(progress_callback, f"Crawling {url}")
    process = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    log = []
    deadline = time.monotonic() + timeout
    try:
        _pump(process, log, progress_callback, cancelled, deadline)
    except BaseException:
        process.kill()
        process.wait()
        raise
    code = process.wait()
    if code != 0:
        tail = "\n".join(log[-TAIL_LINES:])
        raise CrawlError(f"lncrawl exited with {code}:\n{tail}")

    artifact = _pick_artifact(before, url)
    canonical = _peek_url(artifact) or url
    _report(progress_callback, f"Downloaded: {artifact.name}")
    return {"artifact": artifact, "url": canonical, "log": log}


def _pump(process, log: list, progress_callback, cancelled, deadline) -> None:
    """Stream the child's output, reporting progress as it arrives.

    Split on \\r as well as \\n: the tool draws its progress with tqdm, which
    rewrites one line with carriage returns, so readline() would deliver
    nothing at all until the run was over -- the exact "looks hung" failure the
    voice-pool import had.

    select() rather than a blocking read so cancellation and the stall timeout
    stay responsive while the crawler is waiting on the network.
    """
    fd = process.stdout.fileno()
    buffer = b""
    while True:
        ready, _, _ = select.select([fd], [], [], 0.5)
        if ready:
            # One read() syscall, returning whatever has arrived. Popen was
            # opened unbuffered precisely so a half-drawn progress line is not
            # held back waiting for a full buffer.
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            buffer += chunk
            parts = re.split(rb"[\r\n]", buffer)
            buffer = parts.pop()
            for raw in parts:
                _handle_line(_clean(raw), log, progress_callback)
        if cancelled is not None and cancelled():
            raise CrawlCancelled("Cancelled -- stopping the crawler.")
        if time.monotonic() > deadline:
            raise CrawlError("The crawler stopped responding (timed out).")
    if buffer:
        _handle_line(_clean(buffer), log, progress_callback)


def _handle_line(line: str, log: list, progress_callback) -> None:
    if not line:
        return
    log.append(line)
    match = _PROGRESS.match(line)
    if match:
        label, current, total = match.group(1).strip(), int(match.group(2)), int(match.group(3))
        _report(progress_callback, f"{label}: {current}/{total}", current=current, total=total)
        return
    _report(progress_callback, line)


def read_artifact(path) -> dict:
    """The artifact zip as {"meta", "chapters"}, chapters in serial order."""
    path = Path(path)
    chapters = []
    try:
        with zipfile.ZipFile(path) as archive:
            meta = json.loads(archive.read("meta.json"))
            for name in archive.namelist():
                if name.endswith(".json") and Path(name).name != "meta.json":
                    chapters.append(json.loads(archive.read(name)))
    except KeyError:
        raise CrawlError(f"{path.name} has no meta.json -- not a crawler artifact.")
    except (OSError, ValueError, zipfile.BadZipFile) as e:
        raise CrawlError(f"Could not read {path.name}: {e}")
    chapters.sort(key=lambda c: c.get("serial") or 0)
    return {"meta": meta or {}, "chapters": chapters}


def _norm(value: str) -> str:
    """Lowercase alphanumerics, with leading zeros dropped from numbers.

    The zero handling is why this is not a one-liner: the body says "Chapter
    001" and the title says "1.", and those have to compare equal.
    """
    value = re.sub(r"\b0+(\d)", r"\1", (value or "").lower())
    return re.sub(r"[^a-z0-9]", "", value)


def _strip_repeated_heading(blocks: list, title: str) -> list:
    """Drop the body's own copy of the chapter heading, if that is what the
    first block is.

    Deliberately hard to trigger. The block must be short AND, once a leading
    "<word> <number>" is removed from both sides, normalise to exactly the
    title. Measured against the reference book it fires on 40 of 40 chapters,
    including the four whose heading reads "Interlude N" rather than "Chapter
    N". The asymmetry is intentional: failing to strip leaves a heading spoken
    twice, which is audible and fixable, while a looser rule would silently
    eat a real opening paragraph.
    """
    if not blocks or not title:
        return blocks
    first = blocks[0]
    if len(first) > HEADING_MAX_CHARS:
        return blocks
    rest_first = _norm(_TITLE_LEAD.sub("", first, count=1))
    rest_title = _norm(_TITLE_LEAD.sub("", title, count=1))
    if rest_title:
        return blocks[1:] if rest_first == rest_title else blocks
    # A title with no words of its own ("Chapter 5") has to match whole --
    # otherwise every short opening line normalises to the same empty string
    # and would be eaten.
    return blocks[1:] if _norm(first) == _norm(title) else blocks


def chapter_text(html: str, title: str = "") -> str:
    """One chapter's HTML as plain text, with its duplicated heading removed.

    Every block of text, in document order: paragraphs, list items, headings,
    quotes, text sitting directly in a <div>, and tables, one line per row (a
    two-cell row reads "Strength: 10"). It used to keep <p> text only, which
    silently dropped Royal Road's status screens and stat blocks -- tables --
    and anything else not wrapped in a paragraph (issue #64). For a page made
    of paragraphs alone the result is byte-identical to that, so a book
    without such blocks reads exactly as before.
    """
    soup = _soup(html)
    blocks = []
    _walk_blocks(soup.body or soup, blocks)
    if not blocks:
        # A source that does not wrap its prose in any block at all. Better a
        # flat block of text than an empty chapter that strands its unit.
        return re.sub(r"\n{3,}", SEPARATOR, soup.get_text("\n")).strip()
    return SEPARATOR.join(_strip_repeated_heading(blocks, title))


def paragraph_text(html: str, title: str = "") -> str:
    """The <p>-only extraction chapter_text used before 2026-10-03. Kept
    because every chapter imported before then carries a `source_hash` of
    THIS text: "Check for updates" compares those chapters with it, so the
    fuller extraction does not make each of them look edited (see diff)."""
    soup = _soup(html)
    blocks = [b for b in (_clean_block(node.get_text()) for node in soup.find_all("p")) if b]
    if not blocks:
        return re.sub(r"\n{3,}", SEPARATOR, soup.get_text("\n")).strip()
    return SEPARATOR.join(_strip_repeated_heading(blocks, title))


def _soup(html: str) -> BeautifulSoup:
    soup = BeautifulSoup(html or "", "lxml")
    # A <br> inside the heading paragraph separates "Chapter 001" from the
    # title; without this they would run together into one word.
    for br in soup.find_all("br"):
        br.replace_with("\n")
    return soup


def _clean_block(text: str) -> str:
    # Every horizontal whitespace EXCEPT the newlines inserted for <br>.
    # Scraped HTML is full of non-breaking spaces, which \s covers and a
    # literal " \t" class would not.
    block = re.sub(r"[^\S\n]+", " ", text)
    return re.sub(r"\s*\n\s*", "\n", block).strip()


# Elements that hold one block of text; containers that hold blocks; and
# elements whose text is never narrated.
_TEXT_BLOCKS = {"p", "li", "h1", "h2", "h3", "h4", "h5", "h6", "pre", "dt", "dd", "figcaption", "caption"}
_CONTAINERS = {"div", "section", "article", "main", "aside", "header", "footer", "ul", "ol", "dl",
               "blockquote", "figure", "center", "body", "html"}
_SKIPPED = {"script", "style", "noscript", "template", "head", "title", "img", "svg"}


def _has_blocks(node) -> bool:
    return node.find(list(_TEXT_BLOCKS | _CONTAINERS | {"table"})) is not None


def _walk_blocks(node, blocks: list) -> None:
    run = []          # loose text and inline elements between blocks

    def flush():
        text = _clean_block("".join(run))
        if text:
            blocks.append(text)
        run.clear()

    for child in node.children:
        if isinstance(child, Comment):
            continue
        if isinstance(child, NavigableString):
            run.append(str(child))
            continue
        name = child.name
        if name in _SKIPPED:
            continue
        if name == "table":
            flush()
            rows = [_table_row(tr) for tr in child.find_all("tr")]
            text = "\n".join(r for r in rows if r)
            if text:
                blocks.append(text)
        elif (name in _TEXT_BLOCKS or name in _CONTAINERS) and not _has_blocks(child):
            flush()
            text = _clean_block(child.get_text())
            if text:
                blocks.append(text)
        elif name in _TEXT_BLOCKS or name in _CONTAINERS or _has_blocks(child):
            flush()
            _walk_blocks(child, blocks)
        else:
            run.append(child.get_text())
    flush()


def _table_row(tr) -> str:
    cells = [c for c in (_clean_block(td.get_text(" ")).replace("\n", " ")
                         for td in tr.find_all(["td", "th"], recursive=False)) if c]
    if len(cells) == 2:
        label, value = cells
        return f"{label} {value}" if label.endswith(":") else f"{label}: {value}"
    return ", ".join(cells)


def heading_for(title: str) -> str:
    """The line the narrator reads before the chapter.

    "1. Homecoming"                  -> "Chapter 1. Homecoming"
    "Interlude 1 - Crystal Mountain" -> "Interlude 1. Crystal Mountain"
    "Prologue"                       -> "Prologue"

    The number comes from the title, never from `serial`: interludes take
    slots in the ordering without taking chapter numbers.
    """
    title = re.sub(r"\s+", " ", (title or "").strip())
    if not title:
        return ""
    match = _TITLE_LEAD.match(title)
    if not match or not match.group(2):
        return title
    word = (match.group(1) or "Chapter").title()
    number = int(match.group(2))
    rest = title[match.end():].strip()
    return f"{word} {number}. {rest}" if rest else f"{word} {number}"


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# Which extraction a chapter's text and `source_hash` came from. Chapters
# without the key were imported with paragraph_text (before 2026-10-03).
TEXT_VERSION = 2


def assemble(artifact: dict, legacy: bool = False) -> tuple:
    """(text, chapters, report) from a read artifact.

    Chapter records match what `chapters._headings_to_chapters` produces --
    index/start/end/heading/word_count, spans contiguous so each `end` is the
    next `start` -- plus `volume` and three provenance keys that make updating
    possible later: the site's own permalink, the crawler's id, and a hash of
    the extracted text.

    The hash covers the EXTRACTED text, not the source HTML, so a site
    re-rendering its markup does not read as the author having edited the
    chapter.

    `report` carries the two things that must never pass silently:
    `skipped` (a chapter with no text -- an empty unit narrates as nothing and
    strands every artifact named after its label) and `flagged` (a chapter the
    crawler marked incomplete). They are separate because the crawler's flag is
    unreliable in the safe direction: it exits 0 while reporting "1 chapter(s)
    failed to download", and the chapter in question turned out to hold its
    full 56,000 characters -- only an image insert had failed. So inclusion is
    decided by whether there is text, never by `is_done`, and the flag is
    reported for a human to glance at.
    """
    volumes = {v.get("id"): (v.get("serial") or 1) for v in (artifact.get("meta") or {}).get("volumes") or []}
    pieces, records = [], []
    report = {"skipped": [], "flagged": []}
    for chapter in artifact.get("chapters") or []:
        title = (chapter.get("title") or "").strip()
        body = (paragraph_text if legacy else chapter_text)(chapter.get("content") or "", title)
        where = {
            "serial": chapter.get("serial"),
            "title": title,
            "url": chapter.get("url") or "",
        }
        if not body.strip():
            report["skipped"].append(where)
            continue
        if not chapter.get("is_done", True):
            report["flagged"].append(where)
        heading = heading_for(title) or f"Chapter {chapter.get('serial')}"
        pieces.append(f"{heading}{SEPARATOR}{body}")
        records.append({
            "index": len(records) + 1,
            "start": 0,
            "end": 0,
            "heading": heading,
            "word_count": 0,
            "volume": volumes.get(chapter.get("volume_id"), 1),
            "source_url": chapter.get("url") or "",
            "source_id": chapter.get("id") or "",
            "source_hash": _digest(body),
        })
        if not legacy:
            # What a chapter imported before TEXT_VERSION recorded as its
            # hash -- what diff compares such a chapter with.
            records[-1].update(text_version=TEXT_VERSION,
                               legacy_hash=_digest(paragraph_text(chapter.get("content") or "", title)))

    text = SEPARATOR.join(pieces)
    cursor = 0
    for position, (record, piece) in enumerate(zip(records, pieces)):
        record["start"] = cursor
        cursor += len(piece) + (len(SEPARATOR) if position + 1 < len(pieces) else 0)
        record["end"] = cursor
        record["word_count"] = len(text[record["start"]:record["end"]].split())
    return text, records, report


def source_urls(chapter: dict) -> list:
    """Every upstream chapter a book chapter's text came from, in order.

    Usually one: a link import takes its chapters straight from the crawl.
    Several, or a part of one, for a book whose chapters were found by heading
    detection instead (link imports before 2026-09-09) -- see annotate_sources.
    """
    many = chapter.get("source_urls")
    if many:
        return list(many)
    one = chapter.get("source_url")
    return [one] if one else []


def annotate_sources(text: str, chapters: list, crawled_text: str, records: list) -> list | None:
    """Give chapters that record no web address the addresses their text came
    from, by POSITION in the text -- or None if that cannot be proven.

    For link imports made before chapters stored their address. Those books
    took their chapter boundaries from heading detection, not from the crawl:
    Zenith of Sorcery has 41 detected chapters for 40 upstream ones, with one
    split at a stray "Part of" line, so matching by order or count mis-assigns
    everything after it. Re-deriving the chapters from the crawl is not an
    option either -- every label, script and narration manifest is keyed to the
    existing boundaries.

    Proof first: the book text must be byte-identical to the text this crawl
    assembles. Then every chapter's span maps to exact upstream spans, and each
    chapter is tagged with every upstream chapter it overlaps:
      * exactly 1:1      -> source_url + source_hash, like a native link import.
                            The hash is the upstream chapter's, valid because
                            the text is proven identical -- so an author's edit
                            since import is detected like any other.
      * split or merged  -> source_urls only. diff() still sees it; replacing
                            it with a whole upstream chapter would duplicate
                            text, so refresh cannot find a single source for it.
    Returns annotated COPIES; nothing is written here.
    """
    if not chapters or not records or text != crawled_text:
        return None

    def overlaps(chapter, record):
        lo, hi = max(chapter["start"], record["start"]), min(chapter["end"], record["end"])
        # Whitespace-only overlaps are separators between chapters, not content.
        return lo < hi and text[lo:hi].strip() != ""

    covering = [[r for r in records if overlaps(c, r)] for c in chapters]
    for chapter, hits in zip(chapters, covering):
        if not hits and text[chapter["start"]:chapter["end"]].strip():
            return None      # content no upstream chapter accounts for
    shared = {}
    for hits in covering:
        for r in hits:
            shared[r["source_url"]] = shared.get(r["source_url"], 0) + 1

    out = []
    for chapter, hits in zip(chapters, covering):
        urls = [r["source_url"] for r in hits if r.get("source_url")]
        tagged = {**chapter}
        if len(hits) == 1 and shared[hits[0]["source_url"]] == 1:
            tagged.update(source_url=hits[0]["source_url"], source_id=hits[0].get("source_id", ""),
                          source_hash=hits[0]["source_hash"])
        elif urls:
            tagged["source_urls"] = urls
        out.append(tagged)
    return out


def diff(existing: list, records: list) -> dict:
    """What changed upstream, as {"new", "edited", "reordered", "removed"}.

    Identity is the site's own per-chapter permalink. The crawler's uuid is
    stored too but is not the key: it is that database's row id, while the URL
    is the thing the author's site guarantees.

    The three cases are deliberately kept apart because they cost wildly
    different amounts. Appending is free -- existing offsets do not move, so
    everything already extracted, chunked and narrated stays valid. An edit
    inside one chapter costs that one unit. A reordering means the book's
    shape changed, and only the user can say whether that is worth paying for.
    """
    # Each upstream address once, in book order: a chapter split in two at
    # import carries the same address twice, and that is not a reordering.
    known = list(dict.fromkeys(u for c in existing for u in source_urls(c)))
    fresh = [c.get("source_url") or "" for c in records]
    if not existing:
        return {"new": records, "edited": [], "reordered": False, "removed": []}

    if fresh[:len(known)] != known:
        present = set(fresh)
        return {
            "new": [],
            "edited": [],
            "reordered": True,
            "removed": [c for c in existing if not set(source_urls(c)) & present],
        }

    by_url = {c["source_url"]: c for c in records if c.get("source_url")}
    edited = []
    for chapter in existing:
        url = chapter.get("source_url") or ""
        current = by_url.get(url)
        # A chapter ingested before hashes were recorded cannot be compared;
        # reporting it as edited on every check would be noise.
        if not current or not chapter.get("source_hash"):
            continue
        # Compared on the extraction the chapter was imported with: a chapter
        # from before TEXT_VERSION holds paragraph text and a hash of it, so
        # comparing it with the fuller text would report every chapter that
        # has a table as edited by its author.
        if chapter.get("text_version") == current.get("text_version"):
            upstream = current["source_hash"]
        else:
            upstream = current.get("legacy_hash", current["source_hash"])
        if upstream != chapter["source_hash"]:
            edited.append({
                "index": chapter.get("index"),
                "heading": chapter.get("heading"),
                "source_url": url,
            })
    return {"new": records[len(known):], "edited": edited, "reordered": False, "removed": []}


def extend_book(existing_text: str, existing_chapters: list, crawled_text: str,
                 new_records: list, new_unit: bool = False) -> tuple:
    """(combined_text, merged_chapters) for chapters appended to the SAME book.

    `new_unit` marks the first appended chapter as opening a new extraction
    unit (character_modeling.UNIT_START_KEY), so the book's last unit keeps its
    label instead of absorbing a short new chapter -- see last_unit_has_work.

    Existing chapters are copied through untouched -- not one offset moves --
    which is the whole point: every `.done.json`, script `.hash` and narration
    manifest keys off the text CONTENT of a span, so leaving the spans alone
    leaves all of it valid.

    The two-character gap this leaves between the old last chapter and the
    first new one is deliberate, and matches what /api/ingest/append already
    does across volumes. Closing it would mean extending the previous
    chapter's `end` over the separator, changing its text and invalidating the
    one unit that was certainly finished.
    """
    volume = max((c.get("volume") or 1) for c in existing_chapters)
    # Appended chapters follow the book's own convention for the `volume` key.
    # Its mere PRESENCE switches character_modeling.merge_short_chapters to
    # "Book N " labels for the whole project (`multi_volume = any("volume" in
    # c ...)`), and crawl records always carry it. A book whose chapters never
    # had the key -- a file import, or a link import from before 2026-09-09 --
    # gaining one appended chapter therefore relabelled EVERY unit: on Zenith
    # of Sorcery, all 36, "1" -> "Book 1 1", renaming every script, note and
    # manifest of a single-book project for no reason.
    tagged = any("volume" in c for c in existing_chapters)
    # Each selected chapter's own span, never everything from the first one
    # on (issue #72): with A, B on disk and A, X, B, Y upstream, the new
    # chapters are X and Y, and the tail from X carried a second copy of B
    # in an unindexed gap. When the new chapters are the end of the crawl --
    # the usual case -- the spans are contiguous and this is that same tail.
    combined = existing_text + SEPARATOR
    next_index = max(c["index"] for c in existing_chapters) + 1
    appended = []
    for position, record in enumerate(new_records):
        piece = crawled_text[record["start"]:record["end"]]
        if position + 1 == len(new_records) and piece.endswith(SEPARATOR):
            # A span ends with the separator before the next chapter upstream;
            # the book's last one must not, or the next append doubles it.
            piece = piece[:-len(SEPARATOR)]
        chapter = {key: value for key, value in record.items() if key != "volume"}
        chapter.update(index=next_index + position, start=len(combined), end=len(combined) + len(piece))
        if tagged:
            chapter["volume"] = volume
        if new_unit and position == 0:
            chapter[character_modeling.UNIT_START_KEY] = True
        combined += piece
        appended.append(chapter)
    return combined, existing_chapters + appended


def relabel_map(old_text: str, old_chapters: list, new_text: str, new_chapters: list) -> dict:
    """{old_label: new_label} for units the append re-labelled.

    Extraction-unit labels are recomputed from the chapter list, never stored,
    and a trailing group that is too short merges BACKWARDS -- so a new chapter
    can turn unit "38-40" into "38-41" and strand its notes folder, script,
    .hash and narration manifest, all of which are named after the label.

    Units are matched on the chapter they START at, which is stable under
    appending: only the tail can change shape.
    """
    def by_start(chapters, text):
        units = character_modeling.merge_short_chapters(chapters, text=text)
        return {u["chapter_indices"][0]: u["label"] for u in units if u.get("chapter_indices")}

    before, after = by_start(old_chapters, old_text), by_start(new_chapters, new_text)
    return {label: after[start] for start, label in before.items()
            if start in after and after[start] != label}


def last_unit_has_work(vault_path: Path, book_name: str, text: str, chapters: list) -> bool:
    """Whether the book's last extraction unit has a Phase A marker or a script.

    That unit is the one an append would reopen (a short trailing group merges
    backwards), and once any work is done under its label, reopening it redoes
    chunking, extraction and narration for chapters that did not change. A unit
    with no work yet may still grow, so a book imported in batches groups
    exactly as if it had been imported at once.

    Checked over the grouping with skipped chapters included (the one that
    decides the merge) and every kept piece of it, since skipping cuts a unit
    into pieces that carry their own labels.
    """
    everything = character_modeling.merge_short_chapters(chapters, text=text, include_skipped=True)
    if not everything:
        return False
    last = everything[-1]
    span = set(last["chapter_indices"])
    labels = {last["label"]} | {
        unit["label"] for unit in character_modeling.merge_short_chapters(chapters, text=text)
        if span & set(unit["chapter_indices"])
    }
    book = vault.book_dir(vault_path, book_name)
    return any((book / f"Chapter {label}" / ".done.json").is_file()
               or (book / "script" / f"Chapter {label}.json").is_file()
               for label in labels)


def replace_chapter(text: str, chapters: list, index: int, crawled_text: str,
                    record: dict) -> tuple:
    """(new_text, new_chapters) with one chapter's text swapped for the
    upstream version and everything after it shifted.

    This is the cheap half of "the author edited a chapter". Only the edited
    unit re-runs: Phase A and chunking hash a unit's text CONTENT, not its
    position, so every LATER chapter keeps its hash even though its offsets
    moved. That is also why this can never be done for a chapter whose
    identity moved -- see diff(), where a reordering is a question for the
    user rather than an edit.

    The separator that follows the old span is measured and re-applied rather
    than assumed: a book grown by appending does not have the same trailing
    whitespace on its last-at-the-time chapter as a freshly ingested one, and
    guessing would silently move the following chapter by two characters.
    """
    position = next((i for i, c in enumerate(chapters) if c.get("index") == index), None)
    if position is None:
        raise CrawlError(f"This book has no chapter {index}.")
    chapter = chapters[position]
    old_span = text[chapter["start"]:chapter["end"]]
    trailing = old_span[len(old_span.rstrip("\n")):]
    new_span = crawled_text[record["start"]:record["end"]].rstrip("\n") + trailing

    new_text = text[:chapter["start"]] + new_span + text[chapter["end"]:]
    delta = len(new_span) - len(old_span)
    updated = []
    for other in chapters:
        if other is chapter:
            updated.append({
                **other,
                "heading": record["heading"],
                "end": other["end"] + delta,
                "word_count": len(new_span.split()),
                "source_hash": record["source_hash"],
                **({"text_version": record["text_version"]} if record.get("text_version") else {}),
            })
        elif other["start"] > chapter["start"]:
            updated.append({**other, "start": other["start"] + delta, "end": other["end"] + delta})
        else:
            updated.append(dict(other))
    return new_text, updated
