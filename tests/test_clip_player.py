"""Short clips are played from memory, never streamed into a player (2026-10-14).

    .venv/bin/python tests/test_clip_player.py

Streamed straight from the server, each clip was a range request Chromium's
media loader held open; after five clips (three in a busier window) its
requests stopped going out and every later play() waited forever. Reproduced
with the Voices page's own buttons in a hidden app window; clip_player.js
(fetch the clip whole, play a blob: URL) played twelve clips in that same
stuck window. Chapter-length audio keeps its streaming <audio controls>.
"""
import re
import sys
from pathlib import Path

JS = Path(__file__).resolve().parent.parent / "web" / "static" / "v2" / "js"


def test_only_the_clip_player_makes_an_audio_element():
    makers = [p.relative_to(JS).as_posix() for p in JS.rglob("*.js") if re.search(r"new Audio\(", p.read_text())]
    assert makers == ["clip_player.js"], makers


def test_the_clip_player_plays_from_memory():
    source = (JS / "clip_player.js").read_text()
    assert "fetch(url" in source and "URL.createObjectURL" in source and "URL.revokeObjectURL" in source
    # Let go the moment it stops (stop, its end, the next clip), not held until the next play.
    # Checked in an app window: 15 clips made, 15 revoked, none held after stop or the end.
    assert 'stop() { turn++; release(); }' in source and '"ended", () => { release();' in source
    assert 'cache: "no-store"' in source, "never written to the HTTP cache"
    for page in ("pages/voices.js", "pages/packs.js"):
        text = (JS / page).read_text()
        assert "clipPlayer(" in text and ".src =" not in text, page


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
