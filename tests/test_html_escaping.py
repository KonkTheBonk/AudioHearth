"""The UI escapes every value it builds markup from, by default (issue #30).

    .venv/bin/python tests/test_html_escaping.py

Most of what the pages show is LLM output over a user-supplied book, and an
unescaped ${} in an innerHTML template was stored XSS: `</textarea><script>`
in a character description ran in every visitor's browser. escapeHtml existed
and was used in about a quarter of the places -- opt-in drifts. Now markup is
built with html`...` (web/static/v2/js/core.js), which escapes every value
unless it was itself built as html, so forgetting is safe.

Two halves. The helper's rules, run in node. Then the source: the ways the
convention can be undone without anyone noticing, found with a small lexer
(tests/jslex.py) -- markup in a plain template or string, html joined back into
a string (`+`, `.join()`), a value escaped twice (esc() inside html``), a
local named `html` shadowing the tag. No server, no browser.
"""
# hardening-gate: isolated
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import jslex  # noqa: E402

UI = ROOT / "web" / "static" / "v2"
CORE = UI / "js" / "core.js"
MARKUP = re.compile(r"<[a-zA-Z!/]|&[a-z#0-9]+;")
# Builds its markup as a string, escaping every token itself; its own test
# (test_script_view.py) checks the escaping, and the caller wraps it in raw().
STRING_BUILDERS = {"script_marks.js"}


def _sources():
    return [(p, p.read_text(encoding="utf-8")) for p in sorted(UI.rglob("*.js"))]


def _line(src, i):
    return src.count("\n", 0, i) + 1


def _node(script):
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True)
    return json.loads(out.stdout)


def test_html_escapes_values_and_keeps_markup_it_was_given():
    if shutil.which("node") is None:
        print("    (node not installed -- skipped)")
        return
    got = _node(f"""import {{ html, raw, joinHtml }} from {json.dumps(CORE.as_uri())};
const evil = '</textarea><script>alert(1)</script><img src=x onerror=alert(2)>';
const q = `" onmouseover="alert(3)`;
console.log(JSON.stringify([
  String(html`<textarea>${{evil}}</textarea>`),
  String(html`<b title="${{q}}">${{"Tom & Jerry's"}}</b>`),
  String(html`<ul>${{["a<", "b"].map(x => html`<li>${{x}}</li>`)}}</ul>`),
  String(html`${{null}}${{undefined}}${{false}}${{0}}${{""}}`),
  String(html`${{raw("<svg/>")}} ${{html`<i>${{"<x>"}}</i>`}}`),
  joinHtml([], ""), String(joinHtml(["<a>", html`<b>`], html`<br>`)),
]));""")
    assert got[0] == "<textarea>&lt;/textarea&gt;&lt;script&gt;alert(1)&lt;/script&gt;&lt;img src=x onerror=alert(2)&gt;</textarea>"
    assert got[1] == '<b title="&quot; onmouseover=&quot;alert(3)">Tom &amp; Jerry&#39;s</b>'
    assert got[2] == "<ul><li>a&lt;</li><li>b</li></ul>"
    assert got[3] == "0", "null/undefined/false render nothing; 0 is a value"
    assert got[4] == "<svg/> <i>&lt;x&gt;</i>"
    assert got[5] == "", "an empty join is falsy, so `|| fallback` still works"
    assert got[6] == "&lt;a&gt;<br><b>"


def test_no_markup_is_built_outside_html():
    """A plain template or string with markup in it is markup no one escapes."""
    found = []
    for path, src in _sources():
        if path.name in STRING_BUILDERS:
            continue
        for t in jslex.templates(src):
            if t.tag or not MARKUP.search(t.text(src)):
                continue
            # The one allowed shape: every value escaped by hand on the way in
            # (a hot loop building a long string -- text.js wordDiff), then raw().
            if t.interps and all(src[s:e].strip().startswith("esc(") for s, e in t.interps):
                continue
            found.append(f"{path.name}:{_line(src, t.start)} plain template with markup")
        for s, e in jslex.strings(src):
            if MARKUP.search(src[s:e]) and not (path == CORE and _is_core_constant(src, s)):
                found.append(f"{path.name}:{_line(src, s)} string with markup: {src[s:e][:50]}")
    assert not found, "\n".join(found)


def _is_core_constant(src, i):
    """core.js's own escape table and its raw() icons."""
    line = src[src.rfind("\n", 0, i) + 1:src.find("\n", i)]
    return "replace(/[&<>" in line or re.match(r"\s+\w+: raw\('<svg", line) is not None


def test_nothing_is_escaped_twice():
    """html`` escapes its values; esc() inside one shows `&amp;lt;` on the page."""
    found = []
    for path, src in _sources():
        for t in jslex.templates(src):
            if t.tag != "html":
                continue
            for s, e in t.interps:
                inner = [u for u in jslex.templates(src) if s <= u.start < e]
                code = "".join(" " if any(u.start <= k < u.end for u in inner) else src[k] for k in range(s, e))
                if re.search(r"(?<![\w.$])esc\(|\.map\(esc\)", code):
                    found.append(f"{path.name}:{_line(src, s)} {src[s:e].strip()[:60]}")
    assert not found, "\n".join(found)


def test_html_is_never_turned_back_into_a_string():
    """`+` and Array.join() call toString(): the markup becomes text, and the
    next html`` escapes it -- the page shows tags. Use one template, or
    joinHtml()."""
    found = []
    for path, src in _sources():
        for t in jslex.templates(src):
            if t.tag != "html":
                continue
            after = src[t.end:t.end + 200].lstrip()
            before = src[:t.start - len(t.tag)].rstrip()
            if (after.startswith("+") and not after.startswith("++")) or (before.endswith("+") and not before.endswith("++")):
                found.append(f"{path.name}:{_line(src, t.start)} html joined with +")
            if re.match(r"[\s,;)\]}]*\.join\(", src[t.end:t.end + 80]):
                found.append(f"{path.name}:{_line(src, t.end)} html items joined with .join()")
        for m in re.finditer(r"(?<![\w.$])(I\.\w+|tip\([^()]*\)|avatar\([^()]*\))\s*\+(?!\+)|\+\s*(I\.\w+|tip\(|avatar\()", src):
            found.append(f"{path.name}:{_line(src, m.start())} html joined with +: {m.group(0)}")
    assert not found, "\n".join(found)


def test_no_html_inside_a_plain_template():
    """`${html`<b>x</b>`}` in an untagged template is text again: the next
    html`` shows its tags. Seen live on the Cast tab: "<span class=...>5 not
    enriched</span>" (2026-12-28)."""
    bad = []
    for path, src in _sources():
        for t in jslex.templates(src):
            if t.tag == "html" and t.parent is not None and t.parent.tag == "":
                bad.append(f"{path.name}:{_line(src, t.start)}")
    assert not bad, bad


def test_no_markup_inside_an_attribute_value():
    """An html value is put in as it is -- inside title="..." its own quote
    ends the attribute. Text goes there (escaped), markup never."""
    found = []
    for path, src in _sources():
        ts = jslex.templates(src)
        for t in ts:
            if t.tag != "html":
                continue
            for k, (s, e) in enumerate(t.interps):
                text_before = src[t.quasis[k][0]:t.quasis[k][1]]
                if not re.search(r"""=\s*(?:"[^"]*|'[^']*)$""", text_before):
                    continue
                inner = [u for u in ts if s <= u.start < e and u.tag == "html" and re.search(r"[\"'<]", u.text(src))]
                if inner or re.search(r"(?<![\w.$])(I\.\w+|tip\(|avatar\(|raw\()", src[s:e]):
                    found.append(f"{path.name}:{_line(src, s)} {src[s:e].strip()[:60]}")
    assert not found, "\n".join(found)


def test_no_sink_gets_an_unescaped_template():
    found = []
    sink = re.compile(r"\.(innerHTML|outerHTML)\s*\+?=\s*|insertAdjacentHTML\([^,]+,\s*")
    for path, src in _sources():
        if path.name in STRING_BUILDERS:
            continue
        for m in sink.finditer(src):
            rest = src[m.end():m.end() + 200]
            if rest.startswith("`") or rest.startswith("esc(") or "+=" in m.group(0):
                found.append(f"{path.name}:{_line(src, m.start())} {m.group(0)}{rest[:40]}")
    assert not found, "\n".join(found)


def test_nothing_shadows_the_tag():
    found = []
    for path, src in _sources():
        if path.name in STRING_BUILDERS:
            continue
        code = re.sub(r"^import [^;]*;", "", src, flags=re.M)
        if path == CORE:
            code = code.replace("export function html(", "")
        # a declaration, or a parameter: "(a, html) =>", "html =>", "function f(html)"
        for m in re.finditer(r"(?:const|let|var|function)\s+html\b|\(([^()]*,\s*)?html(\s*,[^()]*)?\)\s*(=>|\{)|(?<![\w.$])html\s*=>", code):
            found.append(f"{path.name}: {m.group(0)}")
    assert not found, "\n".join(found)


def test_no_nul_in_the_ui_source():
    """A NUL in an attribute comes back as U+FFFD, so a key built with one never
    matches what was written: "Remove selected" said "Nothing ticked" whatever
    was ticked (2026-12-27). Banned outright: a separator that survives costs nothing."""
    bad = [f"{p.name}:{_line(src, m.start())}" for p, src in _sources()
           for m in re.finditer(r"\\u0000|\\u\{0+\}|\\x00|\\0(?![0-9])|\x00", src)]
    assert not bad, bad


def test_every_module_using_html_imports_it():
    found = []
    for path, src in _sources():
        if path == CORE:
            continue
        imported = re.search(r'import \{([^}]*)\} from "(?:\./|\.\./)core\.js";', src)
        names = {n.strip() for n in imported.group(1).split(",")} if imported else set()
        for name, pattern in (("html", r"(?<![\w.$])html`"), ("raw", r"(?<![\w.$])raw\("), ("joinHtml", r"(?<![\w.$])joinHtml\(")):
            if path.name not in STRING_BUILDERS and re.search(pattern, src) and name not in names:
                found.append(f"{path.name} uses {name} without importing it")
    assert not found, "\n".join(found)


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_") or not callable(fn):
            continue
        try:
            fn()
            print(f"  PASS {name}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
    print(f"{'OK' if not failures else 'FAILED'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)
