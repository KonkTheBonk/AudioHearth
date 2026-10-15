import os
import re
import subprocess
import zipfile
from collections import Counter
from pathlib import Path

OPENING_QUOTES = '"“‘\''
SENTENCE_ENDERS = '.!?…"”’'
MIN_WORDS_PER_PAGE = 20
MAX_INVALID_PAGE_FRACTION = 0.2

# Any format (PDF, LIT, EPUB, RAR, Scanned Images, including a PDF of scanned images)


class SkipBook(Exception):
    """Raised (e.g. by a watermark-review hook) to skip converting the current file."""


class CancelConversion(Exception):
    """Raised (e.g. by a watermark-review hook) to abort the whole run."""


def is_valid_text(text: str, min_words: int = MIN_WORDS_PER_PAGE) -> bool:
    """Heuristic: does this look like real extracted prose, or effectively no text?

    Catches the primary scanned-page signature: text extraction returns
    nothing (or near-nothing) for a page because there's no text layer to
    extract from in the first place. Does NOT catch text that's present but
    diluted with injected garbage (e.g. a watermark) -- a real test PDF had
    exactly that, and word count alone can't distinguish it from clean prose
    since the garbage was a small fraction of an otherwise normal-length
    page (calibrated against real books: both had per-page word counts in
    the hundreds).
    """
    return len(re.findall(r"[A-Za-z']+", text)) >= min_words


class DocumentConverter:
    """Identify a book's format and convert it to plain text for downstream processing."""

    EBOOK_FORMATS = {".mobi", ".prc", ".epub", ".lit"}
    # pandoc's input formats include .rtf but not legacy binary .doc or .pdf.
    PANDOC_FORMATS = {".rtf"}
    UNSUPPORTED_DOC_FORMATS = {".doc"}
    IMAGE_FORMATS = {".jpg", ".jpeg", ".png"}
    ARCHIVE_FORMATS = {".rar", ".zip"}
    # Preference order when an archive holds the same book in multiple
    # formats (real test archives were library dumps with e.g. the same
    # novel as .pdf, .rtf, and .lit side by side) — best extraction quality
    # first, verified during testing.
    FORMAT_PREFERENCE = [".txt", ".epub", ".mobi", ".prc", ".lit", ".rtf", ".pdf"]

    def __init__(self, watermark_hook=None):
        # watermark_hook(pages: list[str]) -> list[str], called with a PDF's
        # raw per-page text right after extraction, before validity checking
        # and paragraph reconstruction. Lets a caller (e.g. main.py's
        # interactive prompt) inspect/clean/reject a page set. Raising
        # SkipBook or CancelConversion from the hook is handled by callers.
        self.watermark_hook = watermark_hook
        self.temp_dir = Path("/tmp/book_conversion")
        self.temp_dir.mkdir(parents=True, exist_ok=True)

    def convert(self, input_path: str):
        """Convert a single file to text, or an archive to {book_name: text}.

        Returns a str for any single-document input. For .rar/.zip, returns a
        dict instead, since an archive can hold multiple distinct books (real
        test archives were library dumps, not one book split into chapters).
        """
        path = Path(input_path)
        ext = path.suffix.lower()

        if ext in self.ARCHIVE_FORMATS:
            return self._convert_archive(input_path)

        if ext in self.IMAGE_FORMATS:
            # Route directly to VisionWorker, one page per image.
            raise NotImplementedError("Direct image ingestion is not implemented yet.")

        if ext in self.UNSUPPORTED_DOC_FORMATS:
            # pandoc only reads .docx/.rtf, not legacy binary .doc.
            raise NotImplementedError(f"{ext} input is not supported yet.")

        if ext == ".txt":
            return self._handle_txt(input_path)

        if ext in self.EBOOK_FORMATS:
            return self._convert_ebook(input_path)

        if ext == ".pdf":
            return self._convert_pdf(input_path)

        if ext in self.PANDOC_FORMATS:
            return self._convert_doc(input_path)

        raise ValueError(f"Unsupported file extension: {ext}")

    def _convert_archive(self, input_path: str) -> dict:
        path = Path(input_path)
        extract_dir = self.temp_dir / f"{path.stem}_extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)

        if path.suffix.lower() == ".rar":
            # No check=True: a real test archive turned out to be a
            # multi-volume RAR set missing its other volumes, so a handful of
            # files hit checksum errors while the rest extracted fine. We
            # want whatever did extract, not an all-or-nothing failure.
            # unar (The Unarchiver, LGPL) rather than RARLAB's non-free unrar:
            # same files on RAR5 single and multi-volume sets, and with a
            # volume missing it still recovers the books that were whole,
            # where unrar extracted nothing (checked 2026-10-15).
            # The studio image installs it; a source checkout may not have it.
            try:
                subprocess.run(
                    ["unar", "-force-overwrite", "-no-directory",
                     "-output-directory", str(extract_dir), str(path)],
                    env=self._external_tool_env(),
                )
            except FileNotFoundError:
                raise FileNotFoundError(
                    "RAR import needs `unar`, which is not installed here. Install it "
                    "(Debian/Ubuntu: unar; Arch: unarchiver; Fedora: unar) or run the "
                    "import inside the Audiobook Studio container, which has it."
                ) from None
        else:
            with zipfile.ZipFile(path) as zf:
                zf.extractall(extract_dir)

        # Group extracted files by (subfolder, filename-without-extension) so
        # the same book present as e.g. .pdf/.rtf/.lit collapses into one
        # entry instead of being converted three times.
        groups: dict[Path, list[Path]] = {}
        for file in extract_dir.rglob("*"):
            if not file.is_file() or file.suffix.lower() not in self.FORMAT_PREFERENCE:
                continue
            key = file.relative_to(extract_dir).with_suffix("")
            groups.setdefault(key, []).append(file)

        books = {}
        for key, candidates in groups.items():
            candidates.sort(key=lambda f: self.FORMAT_PREFERENCE.index(f.suffix.lower()))
            for candidate in candidates:
                try:
                    books[key.name] = self.convert(str(candidate))
                    break
                except (subprocess.CalledProcessError, NotImplementedError, ValueError, SkipBook):
                    continue

        return books

    def _convert_ebook(self, input_path: str) -> str:
        output_txt = self.temp_dir / f"{Path(input_path).stem}.txt"
        subprocess.run(
            ["ebook-convert", str(input_path), str(output_txt)],
            check=True,
            env=self._external_tool_env(),
        )
        return self._handle_txt(str(output_txt))

    def _convert_pdf(self, input_path: str) -> str:
        pages = self._extract_pdf_pages(input_path)
        if self.watermark_hook:
            pages = self.watermark_hook(pages)
        return self._process_pdf_pages(input_path, pages)

    def _extract_pdf_pages(self, input_path: str) -> list:
        output_txt = self.temp_dir / f"{Path(input_path).stem}.txt"
        subprocess.run(
            ["pdftotext", str(input_path), str(output_txt)],
            check=True,
            env=self._external_tool_env(),
        )
        with open(output_txt, "r", encoding="utf-8") as f:
            content = f.read()
        return content.split("\f")

    def _process_pdf_pages(self, input_path: str, pages: list) -> str:
        invalid_pages = [i + 1 for i, page in enumerate(pages) if not is_valid_text(page)]
        if pages and len(invalid_pages) / len(pages) > MAX_INVALID_PAGE_FRACTION:
            # An isolated blank/title page is normal and not an error; this
            # many pages with essentially no extractable text means the PDF
            # is likely scanned. No vision fallback exists yet, so surface
            # this clearly instead of silently returning near-empty text --
            # once VisionWorker exists, route these pages to it instead.
            raise ValueError(
                f"{input_path}: {len(invalid_pages)}/{len(pages)} pages have little to "
                f"no extractable text (likely a scanned PDF); vision fallback is not "
                f"implemented yet."
            )

        return self._clean_text(self._reconstruct_paragraphs("\f".join(pages)))

    def _convert_doc(self, input_path: str) -> str:
        # -t plain, not markdown: the markdown writer escapes quotes/apostrophes
        # (`\"`, `\'`) and wraps styled words in `*emphasis*` markers, which
        # corrupts the prose. We don't need markdown structure here.
        output_txt = self.temp_dir / f"{Path(input_path).stem}.txt"
        subprocess.run(
            ["pandoc", str(input_path), "-t", "plain", "-o", str(output_txt)],
            check=True,
            env=self._external_tool_env(),
        )
        return self._handle_txt(str(output_txt))

    @staticmethod
    def _external_tool_env() -> dict:
        # ebook-convert's shebang is `#!/usr/bin/env python3`. If our own
        # venv's bin/ is ahead of the system one on PATH, `env python3`
        # resolves to the venv's Python, which is missing Calibre's own
        # dependencies (e.g. msgpack), and ebook-convert crashes.
        env = os.environ.copy()
        venv_dir = env.get("VIRTUAL_ENV")
        if venv_dir:
            venv_bin = str(Path(venv_dir) / "bin")
            env["PATH"] = os.pathsep.join(
                p for p in env.get("PATH", "").split(os.pathsep) if p != venv_bin
            )
        return env

    def _handle_txt(self, path: str) -> str:
        with open(path, "r", encoding="utf-8") as f:
            content = f.read()
        return self._clean_text(content)

    def _reconstruct_paragraphs(self, text: str) -> str:
        """Rejoin pdftotext's hard-wrapped lines into paragraphs.

        pdftotext emits one output line per physical line in the source PDF,
        using the same single '\\n' for both a mid-paragraph line wrap and an
        actual paragraph break, with no reliable blank-line separator. Page
        boundaries come through as form-feed ('\\f') characters.

        Heuristic, not exact: a line is treated as ending its paragraph when
        (a) it's followed by a line starting with an opening quote (a new
        speaker's dialogue almost always starts a new paragraph), or (b) it's
        notably shorter than the recent line-length baseline (a wrapped line
        fills most of the column width; the last line of a paragraph usually
        doesn't) and ends in terminal punctuation. Everything else is joined
        with a space, with hyphenated line-wrap breaks rejoined directly.
        Running headers/footers (a short line repeating at the start or end
        of most pages, e.g. the book title) are stripped.
        """
        pages = text.split("\f")

        edge_lines = Counter()
        for page in pages:
            stripped = [l.strip() for l in page.split("\n") if l.strip()]
            if stripped:
                edge_lines[stripped[0]] += 1
                edge_lines[stripped[-1]] += 1
        header_threshold = max(3, len(pages) * 0.3)
        running_furniture = {
            line for line, count in edge_lines.items() if count >= header_threshold
        }

        paragraphs = []
        buffer = ""
        prev_len = 0
        recent_lengths = []

        def flush():
            nonlocal buffer
            if buffer.strip():
                paragraphs.append(buffer.strip())
            buffer = ""

        for page in pages:
            raw_lines = [l.strip() for l in page.split("\n")]
            content_lines = [l for l in raw_lines if l]
            for i, line in enumerate(content_lines):
                is_page_furniture = line in running_furniture or (
                    (i == 0 or i == len(content_lines) - 1) and line.strip(".-").isdigit()
                )
                if is_page_furniture:
                    continue

                if not buffer:
                    buffer = line
                elif buffer.endswith("-") and len(buffer) > 1 and buffer[-2].isalpha() and line[:1].islower():
                    buffer = buffer[:-1] + line
                elif line[:1] in OPENING_QUOTES:
                    flush()
                    buffer = line
                else:
                    baseline = max(recent_lengths) if recent_lengths else prev_len
                    ends_paragraph = baseline and prev_len < baseline * 0.82 and buffer[-1:] in SENTENCE_ENDERS
                    if ends_paragraph:
                        flush()
                        buffer = line
                    else:
                        buffer += " " + line

                recent_lengths.append(len(line))
                recent_lengths[:] = recent_lengths[-5:]
                prev_len = len(line)

            flush()
            recent_lengths.clear()
            prev_len = 0

        return "\n\n".join(paragraphs)

    def _clean_text(self, text: str) -> str:
        # Remove standalone page-number lines, e.g. "\n 5 \n"
        text = re.sub(r'\n\s*\d+\s*\n', '\n', text)
        # Strip soft hyphens (invisible hyphenation points baked into words,
        # e.g. "try\xading") left over from some RTF/DOC sources.
        return text.replace('\xad', '')


class VisionWorker:
    """Transcribes scanned/image-based pages using a local vision model."""

    def __init__(self):
        raise NotImplementedError("VisionWorker is not implemented yet.")
