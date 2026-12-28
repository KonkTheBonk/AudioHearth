"""A popup's listeners end with it.

    .venv/bin/python tests/test_modal_listeners.py

Every panel is drawn into #modal and adds its own click listener to it. On one
shared element they piled up: the second merge of a session also re-sent the
first, by list positions that meant other characters by then (2026-12-28: 4
merges ran as 15). openModal from the real core.js, run in node on a page just
big enough for it.
"""
# hardening-gate: isolated
import json
import subprocess
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parent.parent / "web" / "static" / "v2" / "js" / "core.js"
PAGE = """
class El extends EventTarget {
  constructor(id) { super(); this.id = id; this.className = ""; this.innerHTML = ""; this.classList = { add() {}, remove() {} }; }
  cloneNode() { return new El(this.id); }
  replaceWith(other) { page["#" + this.id] = other; }
  querySelector() { return null; }
}
const page = { "#modal": new El("modal"), "#scrim": new El("scrim") };
globalThis.document = { querySelector: s => page[s] ?? null, querySelectorAll: () => [], addEventListener() {}, documentElement: new El("html"), body: new El("body") };
globalThis.window = globalThis;
globalThis.localStorage = { getItem: () => null, setItem() {} };
"""


def _node(script):
    out = subprocess.run(["node", "--input-type=module", "-e",
                          PAGE + f"const {{ openModal }} = await import({json.dumps(CORE.as_uri())});" + script],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_a_click_reaches_only_the_popup_that_is_open():
    seen = _node("""
      const seen = [];
      for (const n of [1, 2, 3]) {
        openModal({ title: `Merge ${n}` }).addEventListener("click", () => seen.push(n));
        page["#modal"].dispatchEvent(new Event("click"));
      }
      console.log(JSON.stringify(seen));""")
    assert seen == [1, 2, 3], f"earlier popups answered again: {seen}"


def test_the_new_popup_is_the_one_on_the_page():
    assert _node("""
      const first = openModal({ title: "A", wide: true }), second = openModal({ title: "B" });
      console.log(JSON.stringify([first !== second, page["#modal"] === second, second.id, second.className,
        String(second.innerHTML).includes("B")]));""") == [True, True, "modal", "modal", True]


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"ok   {name}")
            except Exception as e:
                failures += 1
                print(f"FAIL {name}: {type(e).__name__}: {e}")
    print(f"{'OK' if not failures else 'FAILED'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)
