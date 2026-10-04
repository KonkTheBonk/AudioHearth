#!/usr/bin/env bash
#
# Start the Audiobook Studio server from any directory.
#
# Replaces the invocation the README used to spell out by hand:
#   cd web && ../.venv/bin/python -m uvicorn server:app --port 8000
#
# Two things in that line are load-bearing and neither is obvious:
#   * the `cd web`, because uvicorn resolves `server:app` relative to CWD;
#   * lib/ being on sys.path, because every module imports by bare name
#     (`import narration`). In the development checkout that happened via a
#     hand-written .pth file in .venv holding an absolute path -- which does
#     not survive a clone, and which `pip install -e .` does not recreate
#     (pyproject declares an application, `py-modules = []`, so nothing is
#     added to sys.path). Setting PYTHONPATH here is what actually makes a
#     fresh checkout runnable.
#
# Extra uvicorn flags are passed through: `./run.sh --reload`,
# `./run.sh --host 0.0.0.0`. They land after the defaults below, and uvicorn
# (click) keeps the last occurrence of an option, so a pass-through --host or
# --port overrides the default rather than conflicting with it.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PYTHON="$ROOT/.venv/bin/python"

if [[ ! -x "$PYTHON" ]]; then
    echo "run.sh: no interpreter at $PYTHON" >&2
    echo "Create the environment first:" >&2
    echo "    python -m venv .venv && .venv/bin/pip install -e ." >&2
    exit 1
fi

# web/ too, not just lib/: --app-dir puts web/ on sys.path for uvicorn's own
# import of server:app, but modules that later do `import config` / `import
# jobs` need it on the path independently of that.
export PYTHONPATH="$ROOT/lib:$ROOT/web${PYTHONPATH:+:$PYTHONPATH}"

# web/server.py pins _ALLOWED_ORIGIN_PORT = 8000, and the origin guard accepts
# same-machine/private-network origins on that port only. Serving on another
# port makes every mutating endpoint reject the browser's requests with 403
# "cross_origin_blocked" while GETs keep working -- which looks like a broken
# UI, not a misconfigured port. Warn rather than refuse: a non-browser client
# sends no Origin header and is unaffected.
host="127.0.0.1"
port="8000"
prev_arg=""
for arg in "$@"; do
    if [[ "$prev_arg" == "--port" && "$arg" != "8000" ]]; then
        echo "run.sh: warning -- serving on port $arg, but the browser origin" >&2
        echo "  guard only accepts port 8000; the UI will 403 on every save." >&2
    fi
    [[ "$prev_arg" == "--port" ]] && port="$arg"
    [[ "$prev_arg" == "--host" ]] && host="$arg"
    prev_arg="$arg"
done

# Both interfaces, before uvicorn's own startup lines. 0.0.0.0 is where the
# server listens, not an address a browser can open.
shown="$host"
[[ "$host" == "0.0.0.0" ]] && shown="localhost"
echo "Audiobook Studio:  http://$shown:$port/"
echo "Classic interface: http://$shown:$port/v2"

# A browser holding a chapter wav for an audio player (a paused player stops
# reading a ~80 MB file) or a job's progress stream keeps a connection open,
# and uvicorn's graceful shutdown waits for it with no limit: Ctrl+C printed
# "Waiting for connections to close" and only a second Ctrl+C -- with a page
# of KeyboardInterrupt/CancelledError tracebacks -- stopped the server. Five
# seconds, then those connections are closed. Jobs are not connections: a
# running job is a thread, and stopping the server stops it either way.
exec "$PYTHON" -m uvicorn server:app \
     --app-dir "$ROOT/web" \
     --host 127.0.0.1 --port 8000 \
     --timeout-graceful-shutdown 5 "$@"
