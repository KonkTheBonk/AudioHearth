"""Every runnable entry point must put lib/ on sys.path itself.

This exists because of a bug that was invisible in the development checkout
for the entire life of the project. `lib/` reached sys.path via a .pth file
someone had written into .venv by hand, holding an absolute path:

    .venv/lib/python3.14/site-packages/ai_audiobook_lib.pth
      -> /mnt/SteamSSD/ai-audiobook/lib

A clone does not get that file, and `pip install -e .` does not recreate it --
pyproject declares an application (`py-modules = []`), so the install adds
nothing to sys.path. Every script that imported a lib module by bare name
therefore worked perfectly for the author and died with ModuleNotFoundError
for anyone else, including the server itself. run.sh fixes the server by
exporting PYTHONPATH; this test covers everything not launched through it.

A file passes if it does not import any lib module, or if it sets sys.path
before the first one. The check is static (ast) rather than a real import
because importing these modules pulls in torch, parselmouth and live service
clients -- far too heavy, and several would try to reach the network.
"""
# hardening-gate: isolated
import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LIB_MODULES = {p.stem for p in (ROOT / "lib").glob("*.py")}

# Directories whose .py files are meant to be run directly.
ENTRY_POINT_GLOBS = ("main.py", "tools/*.py", "scripts/voice_pipeline/*.py", "tests/*.py")


def entry_points():
    seen = []
    for pattern in ENTRY_POINT_GLOBS:
        seen.extend(sorted(ROOT.glob(pattern)))
    return seen


def first_lib_import_line(tree):
    """Line number of the earliest top-level import of a lib module, or None.

    Top-level only: an import tucked inside a function body runs long after
    any sys.path setup at module scope, so it is never the failure case this
    guards against.
    """
    for node in tree.body:
        names = set()
        if isinstance(node, ast.Import):
            names = {a.name.split(".")[0] for a in node.names}
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names = {node.module.split(".")[0]}
        if names & LIB_MODULES:
            return node.lineno
    return None


def sys_path_setup_line(tree):
    """Line number of the first `sys.path.insert(...)` / `sys.path.append(...)`."""
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in ("insert", "append"):
            continue
        target = node.func.value
        if (isinstance(target, ast.Attribute) and target.attr == "path"
                and isinstance(target.value, ast.Name) and target.value.id == "sys"):
            return node.lineno
    return None


def test_entry_points_bootstrap_lib():
    offenders = []
    checked = 0
    for path in entry_points():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        first = first_lib_import_line(tree)
        if first is None:
            continue                      # imports nothing from lib/, nothing to set up
        checked += 1
        setup = sys_path_setup_line(tree)
        if setup is None:
            offenders.append(f"{path.relative_to(ROOT)}: imports lib module at line {first}, "
                             f"no sys.path setup")
        elif setup > first:
            offenders.append(f"{path.relative_to(ROOT)}: sys.path set at line {setup}, "
                             f"but a lib module is imported at line {first}")
    assert not offenders, "entry points that would fail in a fresh clone:\n  " + "\n  ".join(offenders)
    assert checked > 20, f"only {checked} entry points examined -- the glob list looks wrong"
    return checked


def test_lib_modules_were_found():
    """Guard the guard: if LIB_MODULES came out empty every check above passes vacuously."""
    assert len(LIB_MODULES) > 20, f"expected lib/ to hold many modules, found {len(LIB_MODULES)}"
    assert "narration" in LIB_MODULES
    assert "vault" in LIB_MODULES


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if not name.startswith("test_"):
            continue
        try:
            result = fn()
            extra = f" ({result} entry points)" if isinstance(result, int) else ""
            print(f"  PASS {name}{extra}")
        except AssertionError as e:
            failures += 1
            print(f"  FAIL {name}: {e}")
    print(f"\n{'FAILED' if failures else 'OK'} -- {failures} failure(s)")
    sys.exit(1 if failures else 0)
