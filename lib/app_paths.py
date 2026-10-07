"""Where the app keeps its own machine-local state.

In a checkout that is the checkout itself -- web/config.json, endpoints.json,
web/bad_seeds*.local.json, web/data, local/logs -- which is why every one of
those paths used to be built from __file__. A container image holds the code
read-only and is replaced on every update, so the same files have to live
somewhere else: AUDIOBOOK_STATE_DIR names that folder and keeps the checkout's
layout inside it, so pointing it at a checkout uses exactly that checkout's
files.

Read once, at import: the variable is fixed for the life of a process, and
tests patch the module constants built from it, not this.
"""
import os
from pathlib import Path

CODE_ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = Path(os.environ.get("AUDIOBOOK_STATE_DIR") or CODE_ROOT).expanduser()


def state(*parts) -> Path:
    return STATE_DIR.joinpath(*parts)
