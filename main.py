import argparse
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "lib"))

import chapters  # noqa: E402
import character_modeling  # noqa: E402
import scene_chunking  # noqa: E402
import watermark  # noqa: E402
from formater import CancelConversion, DocumentConverter, SkipBook  # noqa: E402
from vault import default_vault  # noqa: E402

# $AUDIOBOOK_VAULT, else the web UI's configured vault_path, else
# ~/AudioBookVault -- see lib/vault.py. --vault still overrides it per run.
DEFAULT_VAULT = str(default_vault())


def _write(text: str, output_path: Path) -> None:
    output_path.write_text(text, encoding="utf-8")
    print(f"Wrote {output_path}")


def _process_book(
    name: str, text: str, output_dir: Path, verify_chapters: bool,
    vault_path: Path = None, detected=None,
) -> None:
    _write(text, output_dir / f"{name}.txt")

    if detected is None:
        detected = chapters.build_chapters(text)
        if not detected:
            print("No chapter structure detected; falling back to fixed-size sections.")
            detected = chapters.detect_fixed_size_chapters(text)
    chapters_path = output_dir / f"{name}.chapters.json"
    chapters_path.write_text(json.dumps(detected, indent=2), encoding="utf-8")
    print(f"Detected {len(detected)} chapter(s) -> {chapters_path}")
    for c in detected:
        print(f"  {c['index']}. {c['heading'][:70]!r} ({c['word_count']} words)")

    if verify_chapters and detected:
        print("Verifying with LLM...")
        issues = chapters.verify_with_llm(detected)
        if issues:
            print("Possible issues found:")
            for issue in issues:
                print(f"  chapter {issue.get('index')}: {issue.get('issue')}")
        else:
            print("No issues found.")

    if not detected:
        print(f"No chapters detected for {name!r} -- skipping character modeling and scene chunking.")
        return

    if vault_path is None:
        run_pipeline = input(
            f"\nContinue to character modeling and scene chunking for {name!r}? [Y/n]: "
        ).strip().lower()
        if run_pipeline.startswith("n"):
            return
        vault_arg = input(f"Obsidian vault path [{DEFAULT_VAULT}]: ").strip()
        vault_path = Path(vault_arg) if vault_arg else Path(DEFAULT_VAULT)

    print(f"\n=== Character modeling: {name!r} ===")
    character_modeling.run_phase_a(text, detected, name, vault_path)
    character_modeling.run_phase_b(vault_path, name)

    characters_path = vault_path / name / "characters.json"
    if not characters_path.is_file():
        print(f"No characters.json produced for {name!r} -- skipping scene chunking.")
        return
    cast = json.loads(characters_path.read_text(encoding="utf-8"))
    print(f"{len(cast)} character(s) found -> {characters_path}")

    print(f"\n=== Scene chunking: {name!r} ===")
    scene_chunking.run_phase_4(text, detected, cast, vault_path, name)

    print(
        f"\n=== {name!r}: stages 1-4 complete ===\n"
        "Voice generation (stage 5), final narration synthesis (stage 6), and "
        "mastering/assembly (stage 7) are not yet wired into this pipeline -- "
        "see scripts/voice_pipeline/ for the current standalone tools."
    )


def _make_watermark_hook():
    def hook(pages: list) -> list:
        leading, trailing = watermark.detect_repeating_blocks(pages)
        if not leading and not trailing:
            return pages
        print("\nDetected a possible repeating watermark:")
        if leading:
            print("--- start of page ---")
            print("\n".join(leading))
        if trailing:
            print("--- end of page ---")
            print("\n".join(trailing))
        print("---")
        choice = input("Remove it, keep it, skip this book, or cancel? [r/k/s/c]: ").strip().lower()
        if choice.startswith("r"):
            return watermark.strip_blocks(pages, leading, trailing)
        if choice.startswith("s"):
            raise SkipBook()
        if choice.startswith("c"):
            raise CancelConversion()
        return pages

    return hook


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert a book (or an archive of books) to plain text."
    )
    parser.add_argument("input", nargs="?", help="Path to a book file or .rar/.zip archive")
    parser.add_argument(
        "-o", "--output-dir", default=None, help="Directory to write converted .txt file(s) to"
    )
    args = parser.parse_args()

    if args.input:
        input_arg, output_arg = args.input, args.output_dir or "."
    else:
        input_arg = input("Please specify source file: ").strip()
        output_arg = input("Please specify output path: ").strip() or "."

    input_path = Path(input_arg)
    output_dir = Path(output_arg)
    output_dir.mkdir(parents=True, exist_ok=True)

    enable_watermark = input("Enable watermark detection? [y/N]: ").strip().lower().startswith("y")
    verify_chapters = input("Verify detected chapters with LLM? [y/N]: ").strip().lower().startswith("y")
    converter = DocumentConverter(watermark_hook=_make_watermark_hook() if enable_watermark else None)

    if input_path.suffix.lower() == ".epub":
        try:
            text, detected = chapters.extract_epub(str(input_path))
            _process_book(input_path.stem, text, output_dir, verify_chapters, detected=detected)
            return
        except ValueError:
            pass  # no native TOC -- fall through to the normal convert + regex-detect path

    try:
        result = converter.convert(str(input_path))
    except CancelConversion:
        print("Cancelled.")
        sys.exit(0)
    except SkipBook:
        print(f"Skipped {input_path}.")
        sys.exit(0)
    except (NotImplementedError, ValueError, FileNotFoundError, subprocess.CalledProcessError) as e:
        print(f"Failed to convert {input_path}: {e}", file=sys.stderr)
        sys.exit(1)

    if isinstance(result, dict):
        for name, text in result.items():
            _process_book(name, text, output_dir, verify_chapters)
    else:
        _process_book(input_path.stem, result, output_dir, verify_chapters)


if __name__ == "__main__":
    main()
