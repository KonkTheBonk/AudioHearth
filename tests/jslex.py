"""A small JavaScript lexer: just enough to find every template literal in the
UI's source, with its tag, its text parts and its ${...} parts.

Used by tests/test_html_escaping.py. Not a parser -- it skips strings,
comments and regex literals so that their contents are never mistaken for
code, and tracks braces so that a ${...} ends where it really ends (nested
templates and object literals included).
"""
from dataclasses import dataclass, field

_REGEX_AFTER_PUNCT = set("(,=:[!&|?{};+-*%<>~^")
_REGEX_AFTER_WORD = {"return", "typeof", "case", "do", "else", "in", "of", "new", "delete", "void", "throw",
                     "instanceof", "yield", "await"}


@dataclass
class Template:
    start: int                      # index of the opening backtick
    end: int = 0                    # index just past the closing backtick
    tag: str = ""                   # the identifier right before the backtick ("html"), or ""
    quasis: list = field(default_factory=list)    # (start, end) of each text part
    interps: list = field(default_factory=list)   # (start, end) of each ${...} expression
    parent: "Template | None" = None

    def text(self, src):
        return "".join(src[s:e] for s, e in self.quasis)


def _skip_string(src, i):
    quote, i = src[i], i + 1
    while src[i] != quote:
        i += 2 if src[i] == "\\" else 1
    return i + 1


def _skip_regex(src, i):
    i += 1
    in_class = False
    while True:
        c = src[i]
        if c == "\\":
            i += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif c == "/" and not in_class:
            break
        elif c == "\n":
            raise SyntaxError(f"unterminated regex at {i}")
        i += 1
    i += 1
    while i < len(src) and src[i].isalpha():
        i += 1
    return i


def _regex_allowed(last):
    if not last:
        return True
    kind, _, value = last.partition(":")
    if kind == "punct":
        return value in _REGEX_AFTER_PUNCT
    if kind == "word":
        return value in _REGEX_AFTER_WORD
    return False


def _scan(src, i, out, parent, until_brace, strings=None):
    depth, last, n = 0, "", len(src)
    while i < n:
        c = src[i]
        if c in " \t\r\n":
            i += 1
        elif src.startswith("//", i):
            i = src.find("\n", i)
            i = n if i < 0 else i
        elif src.startswith("/*", i):
            i = src.index("*/", i) + 2
        elif c in "'\"":
            end = _skip_string(src, i)
            if strings is not None:
                strings.append((i, end))
            i, last = end, "value"
        elif c == "`":
            i, last = _scan_template(src, i, out, parent, strings), "value"
        elif c == "/":
            if _regex_allowed(last):
                i, last = _skip_regex(src, i), "value"
            else:
                i, last = i + 1, "punct:/"
        elif c == "{":
            depth, i, last = depth + 1, i + 1, "punct:{"
        elif c == "}":
            if until_brace and depth == 0:
                return i
            depth, i, last = depth - 1, i + 1, "punct:}"
        elif c.isalnum() or c in "_$":
            j = i
            while j < n and (src[j].isalnum() or src[j] in "_$"):
                j += 1
            word = src[i:j]
            last = "word:" + word if not word[0].isdigit() else "value"
            i = j
        elif c in ")]":
            i, last = i + 1, "value"
        else:
            i, last = i + 1, "punct:" + c
    if until_brace:
        raise SyntaxError("unterminated ${")
    return i


def _scan_template(src, i, out, parent, strings=None):
    j = i
    while j > 0 and (src[j - 1].isalnum() or src[j - 1] in "_$."):
        j -= 1
    t = Template(start=i, tag=src[j:i], parent=parent)
    out.append(t)
    k = q = i + 1
    while True:
        c = src[k]
        if c == "\\":
            k += 2
        elif c == "`":
            t.quasis.append((q, k))
            t.end = k + 1
            return t.end
        elif src.startswith("${", k):
            t.quasis.append((q, k))
            end = _scan(src, k + 2, out, t, until_brace=True, strings=strings)
            t.interps.append((k + 2, end))
            k = q = end + 1
        else:
            k += 1


def templates(src):
    """Every template literal in `src`, outermost first in source order."""
    out = []
    _scan(src, 0, out, None, until_brace=False)
    return sorted(out, key=lambda t: t.start)


def strings(src):
    """(start, end) of every quoted string literal in code -- inside ${...}
    too, never the text of a template."""
    out = []
    _scan(src, 0, [], None, until_brace=False, strings=out)
    return sorted(out)


def matching_paren(src, i):
    """Index of the ')' closing the '(' at src[i], skipping strings,
    templates, comments and regexes."""
    depth, j = 0, i
    while True:
        c = src[j]
        if c in "'\"":
            j = _skip_string(src, j)
            continue
        if c == "`":
            j = _scan_template(src, j, [], None)
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j
        j += 1
