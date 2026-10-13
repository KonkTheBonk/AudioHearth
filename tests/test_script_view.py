"""The script view shows what generation reads: added words marked by the
layer that added them, and where a line is cut into several clips (2026-10-13).

    .venv/bin/python tests/test_script_view.py

The Recording booth's script dialog showed the narrated text, but a vocal
event and a rewrite looked the same and nothing said where a long line became
two clips -- what the user needed to place a burst of noise at a clip's end.
No model, no server; the JS helper runs in node.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "lib"))
# Hermetic: never the user's loaded project (see tests/test_voice_packs.py).
os.environ["AUDIOBOOK_PROJECT"] = str(Path(tempfile.mkdtemp()) / "no-project")

import audio_backend    # noqa: E402
import breeze_narration  # noqa: E402
import narration        # noqa: E402
import text_chunking    # noqa: E402

MODULE = ROOT / "web" / "static" / "v2" / "js" / "script_marks.js"
LONG = " ".join(f"Sentence number {n} goes on for a while, as narration does." for n in range(12))


def _line(speaker, text, direction=None):
    return {"speaker": speaker, "text": text, "emotion": "neutral", "sentence_emotions": ["neutral"],
            **({"direction": direction} if direction else {})}


def test_clip_starts_follow_the_words_across_and_inside_lines():
    texts = ["One. Two.", "Three four.", "Five."]
    assert text_chunking.clip_starts(texts, ["One.", "Two. Three four.", "Five."]) == [(0, 0), (0, 5), (2, 0)]
    assert text_chunking.clip_starts(texts, ["One. Two.", "Three"]) is None, "words left over: unknown"
    assert text_chunking.clip_starts(texts, ["One. Two. Three", "five."]) is None, "a different word: unknown"


def _cuts(backend, lines):
    saved = audio_backend.active
    audio_backend.active = lambda: backend
    try:
        characters = [{"name": "Narrator"}, {"name": "Mara"}]
        return narration.clip_cuts("Book", "1", lines, characters, presence={})
    finally:
        audio_backend.active = saved


def test_a_long_line_is_marked_where_generation_cuts_it():
    lines = [_line("NARRATOR", "Night fell."), _line("NARRATOR", "***"), _line("MARA", LONG, "warm, then tired"),
             _line("NARRATOR", "The fire crackled.")]
    for backend in ("breeze", "qwen"):
        cuts = _cuts(backend, lines)
        assert set(cuts) == {2}, (backend, cuts)          # the silent line is folded out, indices stay the script's
        assert all(LONG[o - 2:o] == ". " for o in cuts[2]), "a cut lands at a sentence start"
    # The same chunks narration renders: rebuilt from resolve_units' own helper.
    speaker_map = {"NARRATOR": "Narrator", "MARA": "Mara"}
    chunks = [c[0] for _, part in breeze_narration.clip_chunks(lines, speaker_map, 0) for c in part]
    pieces = [LONG[a:b].strip() for a, b in zip([0] + _cuts("breeze", lines)[2], _cuts("breeze", lines)[2] + [len(LONG)])]
    assert [c for c in chunks if c.startswith("Sentence")] == pieces


def _marks(*args):
    script = (f"import {{ narratedHtml }} from {json.dumps(MODULE.as_uri())};"
              f"console.log(JSON.stringify({json.dumps(list(args))}.map(a => narratedHtml(...a))))")
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_only_added_words_are_marked_by_the_layer_that_added_them():
    if shutil.which("node") is None:
        print("    (node not installed -- skipped)")
        return
    rewrite_and_event, event_only, cut, unchanged, escaped = _marks(
        ["Hello friend.", "Hello there friend.", "(laugh) Hello there friend.", []],
        ["Yes!", "Yes!", "(laugh) Yes!", []],
        ["One. Two.", "One. Two.", "One. Two.", [5]],
        ["Fine.", "Fine.", "Fine.", []],
        ["a <b>", "a <b>", "a <b>", []])
    assert rewrite_and_event == '<mark class="ev">(laugh)</mark> Hello <mark class="rw">there</mark> friend.'
    assert event_only == '<mark class="ev">(laugh)</mark> Yes!'
    assert cut == 'One. <span class="clip-cut" title="A new clip starts here"></span>Two.'
    assert unchanged == "Fine." and escaped == "a &lt;b&gt;"


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)
